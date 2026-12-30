"""Core CDISC SDTM domain transformation, variable naming, and PHI-safe row mapping."""

from __future__ import annotations

import asyncio
import functools
import math
import re
import warnings
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from collections.abc import (
    Set as AbstractSet,
)
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel

from imednet.utils.async_bridge import maybe_to_thread
from imednet.utils.security import (
    SensitivityRegistry,
    global_sensitivity_registry,
    mask_clinical_phi,
)

try:
    import pandas as pd
except ImportError:
    pd = None  # type: ignore[assignment, unused-ignore]

_MASKED_SENTINEL = "***MASKED***"
_SDTM_RECORDS_SORT = "subjectKey,asc;recordId,asc"
_ISO_YEAR_RE = re.compile(r"^\d{4}$")
_ISO_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_PARTIAL_UNKNOWN_YEAR_RE = re.compile(
    r"^(\d{4})-(?:"
    r"(?:UN|UNK)(?:-(?:UN|UNK|-|0[1-9]|[12]\d|3[01]))?"
    r"|-(?:-|0[1-9]|[12]\d|3[01])?"
    r"|(?:0[1-9]|1[0-2])-(?:UN|UNK|-)"
    r")$",
    re.IGNORECASE,
)
_MONTH_NAME_PATTERN = (
    r"JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUN(?:E)?|"
    r"JUL(?:Y)?|AUG(?:UST)?|SEP(?:TEMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?"
)
_PARTIAL_DMY_YEAR_RE = re.compile(
    rf"^(?:(?:UN|UNK)-(?:UN|UNK|{_MONTH_NAME_PATTERN})|(?:0?[1-9]|[12]\d|3[01])-(?:UN|UNK))-(\d{{4}})$",
    re.IGNORECASE,
)
_MM_DD_YYYY_PATTERN = re.compile(
    r"^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])-([0-9]{4})"
    r"(?:[ T]([0-2][0-9]):([0-5][0-9]):([0-5][0-9])(?:\.[0-9]+)?)?"
    r"(?:Z|[+-][0-9]{2}:?[0-9]{2})?$"
)
_NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]+")
_UNSET_PIPELINE: Any = object()
_ASYNC_ORDER_CHUNK_SIZE = 256
_ASYNC_ORDER_INLINE_THRESHOLD = 64

_SdtmSortKey = tuple[
    tuple[int, str, str],
    tuple[tuple[int, str], ...],
    tuple[int, int, str],
    int,
]
_SdtmOrderEntry = tuple[str, str, _SdtmSortKey, int, Any]


def _is_deleted_record(rec: Any) -> bool:
    """Return True if an EDC record or mapping is marked deleted/voided."""
    if isinstance(rec, BaseModel):
        rec_ns = rec.__dict__
        if "deleted" in rec_ns:
            val = rec_ns["deleted"]
        elif hasattr(type(rec), "deleted"):
            val = getattr(rec, "deleted", None)
        else:
            return False
    elif isinstance(rec, Mapping):
        val = rec.get("deleted")
    else:
        val = getattr(rec, "deleted", None)
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in {"true", "1", "yes", "y"}
    return False


@functools.lru_cache(maxsize=2048)
def _parse_dtc_string(val_str: str) -> tuple[str, int | None]:
    """Parse a non-empty date/datetime string into (formatted_dtc, year_or_none)."""
    # Check standard date-only pattern YYYY-MM-DD
    if len(val_str) == 10 and val_str[4] == "-" and val_str[7] == "-":
        try:
            d = date.fromisoformat(val_str)
            return d.isoformat(), d.year
        except ValueError:
            pass

    # Try fast ISO datetime parsing (handles YYYY-MM-DDTHH:MM:SS, space-separated, fractional seconds, tz)
    try:
        dt = datetime.fromisoformat(val_str)
        iso_out = dt.isoformat()
        if val_str[-1] in ("Z", "z") and iso_out.endswith("+00:00"):
            iso_out = f"{iso_out[:-6]}Z"
        return iso_out, dt.year
    except ValueError:
        pass

    # Dispatch remaining string formats by delimiter and length
    if "/" in val_str:
        if ":" in val_str and len(val_str) >= 19:
            fmt = None
            if val_str[4] == "/" and val_str[7] == "/":
                fmt = "%Y/%m/%d %H:%M:%S.%f" if "." in val_str else "%Y/%m/%d %H:%M:%S"
            elif val_str[2] == "/" and val_str[5] == "/":
                fmt = "%m/%d/%Y %H:%M:%S.%f" if "." in val_str else "%m/%d/%Y %H:%M:%S"
            if fmt:
                try:
                    parsed_dt = datetime.strptime(val_str, fmt)
                    return parsed_dt.isoformat(), parsed_dt.year
                except ValueError:
                    pass
        elif len(val_str) == 10:
            fmt = None
            if val_str[2] == "/" and val_str[5] == "/":
                fmt = "%m/%d/%Y"
            elif val_str[4] == "/" and val_str[7] == "/":
                fmt = "%Y/%m/%d"
            if fmt:
                try:
                    parsed_dt = datetime.strptime(val_str, fmt)
                    return parsed_dt.strftime("%Y-%m-%d"), parsed_dt.year
                except ValueError:
                    pass
    elif "-" in val_str:
        mdy_match = _MM_DD_YYYY_PATTERN.match(val_str)
        if mdy_match:
            month_s, day_s, year_s = mdy_match.group(1), mdy_match.group(2), mdy_match.group(3)
            rest = val_str[10:]
            try:
                if not rest:
                    parsed_d = date(int(year_s), int(month_s), int(day_s))
                    return parsed_d.isoformat(), parsed_d.year
                iso_cand = f"{year_s}-{month_s}-{day_s}T{rest[1:]}"
                parsed_dt = datetime.fromisoformat(iso_cand)
                iso_out = parsed_dt.isoformat()
                if rest[-1] in ("Z", "z") and iso_out.endswith("+00:00"):
                    iso_out = f"{iso_out[:-6]}Z"
                return iso_out, parsed_dt.year
            except ValueError:
                pass
        elif len(val_str) == 11 and val_str[2] == "-" and val_str[6] == "-":
            try:
                parsed_dt = datetime.strptime(val_str, "%d-%b-%Y")
                return parsed_dt.strftime("%Y-%m-%d"), parsed_dt.year
            except ValueError:
                pass
        elif val_str.count("-") == 2:
            parts = val_str.split("-")
            if len(parts) == 3 and parts[0].isdigit() and parts[2].isdigit():
                for fmt in ("%d-%b-%Y", "%d-%B-%Y"):
                    try:
                        parsed_dt = datetime.strptime(val_str, fmt)
                        return parsed_dt.strftime("%Y-%m-%d"), parsed_dt.year
                    except ValueError:
                        pass

    if _ISO_YEAR_RE.match(val_str):
        return val_str, int(val_str)
    ym_match = _ISO_YEAR_MONTH_RE.match(val_str)
    if ym_match:
        return val_str, int(ym_match.group(1))
    unk_match = _PARTIAL_UNKNOWN_YEAR_RE.match(val_str)
    if unk_match:
        return val_str, int(unk_match.group(1))
    dmy_unk_match = _PARTIAL_DMY_YEAR_RE.match(val_str)
    if dmy_unk_match:
        return val_str, int(dmy_unk_match.group(1))

    return val_str, None


def format_iso8601_dtc(
    val: Any,
    *,
    mask_phi: bool = False,
    redact_to_year: bool = False,
) -> str | None:
    """Convert a timestamp/date value to standard CDISC ISO 8601 DTC string.

    Args:
        val: Date, datetime, string, or numeric value to convert.
        mask_phi: When True, redact parsed dates to a four-digit ISO 8601 year or None.
        redact_to_year: Alias for ``mask_phi`` to emit only ``YYYY`` or None.

    Returns:
        Formatted ISO 8601 string (e.g. '2026-01-15T09:30:00', '2026-01-15', or '1985'),
        or None when missing or redacted without a valid year.
    """
    should_redact = mask_phi or redact_to_year
    if val is None:
        return None
    if isinstance(val, str):
        val_str = val.strip()
        if not val_str or val_str == _MASKED_SENTINEL:
            return None
        formatted, parsed_year = _parse_dtc_string(val_str)
        if should_redact:
            return f"{parsed_year:04d}" if parsed_year is not None else None
        return formatted
    if isinstance(val, bool):
        return None if should_redact else str(val)
    if isinstance(val, datetime):
        return f"{val.year:04d}" if should_redact else val.isoformat()
    if isinstance(val, date):
        return f"{val.year:04d}" if should_redact else val.isoformat()
    if isinstance(val, int):
        if should_redact:
            return f"{val:04d}" if 1000 <= val <= 9999 else None
        return str(val)
    if isinstance(val, float) and math.isnan(val):
        return None
    if not isinstance(val, (list, tuple, dict, set)) and pd is not None and bool(pd.isna(val)):
        return None
    return None if should_redact else str(val)


def _format_sdtm_spid(val: Any) -> str | None:
    """Coerce sponsor-defined identifier (--SPID) values to CDISC character strings."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        stripped = val.strip()
        return stripped if stripped else None
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return str(int(val)) if val.is_integer() else str(val)
    if not isinstance(val, (list, tuple, dict, set)) and pd is not None and bool(pd.isna(val)):
        return None
    text = str(val).strip()
    return text if text else None


def _format_sdtm_dvstat(val: Any) -> str | None:
    """Restrict Events --STAT (DVSTAT) to 'NOT DONE' or None per CDISC SDTM v1.7."""
    if isinstance(val, str) and val.strip().upper() == "NOT DONE":
        return "NOT DONE"
    return None


def _format_sdtm_flag(val: Any) -> str | None:
    """Format boolean flag values into CDISC standard 'Y' or 'N'."""
    if val is None:
        return None
    if isinstance(val, bool):
        return "Y" if val else "N"
    if isinstance(val, str):
        v = val.strip().upper()
        if v in ("Y", "YES", "TRUE", "1"):
            return "Y"
        if v in ("N", "NO", "FALSE", "0"):
            return "N"
        return val
    if pd is not None and pd.isna(val):
        return None
    return "Y" if bool(val) else "N"


@functools.lru_cache(maxsize=1024)
def _normalize_key(key: str) -> str:
    """Normalize a key name by removing underscores and converting to lowercase."""
    return key.replace("_", "").lower()


@functools.lru_cache(maxsize=1024)
def _collapse_alnum_key(key: str) -> str:
    """Collapse non-alphanumeric delimiters and lowercase a field key."""
    return _NON_ALNUM_RE.sub("", key).lower()


def _is_birth_dtc_key(key: str) -> bool:
    """Return True when *key* represents a CDISC birth-date DTC/DAT variable."""
    return _collapse_alnum_key(key).endswith(("brthdtc", "brthdat"))


SDTM_DOMAIN_SPECS: dict[str, dict[str, Any]] = {
    "AE": {
        "domain": "AE",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "AESEQ",
            "AETERM",
            "AEDECOD",
            "AESEV",
            "AESER",
            "AESTDTC",
            "AEENDTC",
            "AEOUT",
            "AEREL",
            "AEACN",
        ],
        "aliases": {
            "AETERM": ["aeTerm", "ae_term", "AETERM", "aeterm", "ae_name", "term"],
            "AEDECOD": ["aeDecod", "ae_decod", "AEDECOD", "aedecod", "preferred_term", "pt"],
            "AESEV": ["aeSeverity", "ae_severity", "AESEV", "aesev", "severity"],
            "AESER": ["aeSerious", "ae_serious", "AESER", "aeser", "serious"],
            "AESTDTC": [
                "aeStartDate",
                "ae_start_date",
                "AESTDTC",
                "aestdtc",
                "start_date",
                "startDate",
            ],
            "AEENDTC": ["aeEndDate", "ae_end_date", "AEENDTC", "aeendtc", "end_date", "endDate"],
            "AEOUT": ["aeOutcome", "ae_outcome", "AEOUT", "aeout", "outcome"],
            "AEREL": [
                "aeRelationship",
                "ae_relationship",
                "AEREL",
                "aerel",
                "relationship",
                "causality",
            ],
            "AEACN": ["aeActionTaken", "ae_action_taken", "AEACN", "aeacn", "action_taken"],
        },
        "flags": {"AESER"},
        "dtc": {"AESTDTC", "AEENDTC"},
        "primary_dtc": "AESTDTC",
        "topic_vars": ("AETERM",),
    },
    "DV": {
        "domain": "DV",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "DVSEQ",
            "DVTERM",
            "DVCAT",
            "DVSEV",
            "DVSTDTC",
            "DVSTAT",
        ],
        "aliases": {
            "DVTERM": [
                "dvTerm",
                "dv_term",
                "DVTERM",
                "dvterm",
                "deviation_term",
                "description",
                "term",
            ],
            "DVCAT": ["dvCategory", "dv_category", "DVCAT", "dvcat", "category"],
            "DVSEV": ["dvSeverity", "dv_severity", "DVSEV", "dvsev", "severity"],
            "DVSTDTC": ["dvDate", "dv_date", "DVSTDTC", "dvstdtc", "deviation_date", "date"],
            "DVSTAT": ["dvStatus", "dv_status", "DVSTAT", "dvstat", "status"],
        },
        "flags": set(),
        "dtc": {"DVSTDTC"},
        "primary_dtc": "DVSTDTC",
        "topic_vars": ("DVTERM",),
    },
    "DE": {
        "domain": "DE",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "DESEQ",
            "DETERM",
            "DECAT",
            "DESER",
            "DESPID",
            "DESTDTC",
        ],
        "aliases": {
            "DETERM": [
                "deTerm",
                "de_term",
                "DETERM",
                "determ",
                "ddTerm",
                "dd_term",
                "deficiency_term",
                "device_deficiency",
                "term",
            ],
            "DECAT": [
                "deCategory",
                "de_category",
                "DECAT",
                "decat",
                "ddCategory",
                "dd_category",
                "category",
            ],
            "DESER": [
                "deSerious",
                "de_serious",
                "DESER",
                "deser",
                "ddSerious",
                "dd_serious",
                "serious",
            ],
            "DESPID": ["deSpid", "de_spid", "DESPID", "despid", "ddSpid", "dd_spid", "spid"],
            "DESTDTC": [
                "deDate",
                "de_date",
                "DESTDTC",
                "destdtc",
                "ddDate",
                "dd_date",
                "deficiency_date",
                "start_date",
                "date",
            ],
        },
        "flags": {"DESER"},
        "dtc": {"DESTDTC"},
        "primary_dtc": "DESTDTC",
        "topic_vars": ("DETERM",),
    },
    "DD": {
        "domain": "DD",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "DDSEQ",
            "DDTESTCD",
            "DDTEST",
            "DDORRES",
            "DDDTC",
            "DDSPID",
        ],
        "aliases": {
            "DDTESTCD": [
                "ddTestCd",
                "ddTestcd",
                "dd_test_cd",
                "dd_testcd",
                "DDTESTCD",
                "ddtestcd",
                "test_code",
                "test_cd",
                "testcd",
            ],
            "DDTEST": ["ddTest", "dd_test", "DDTEST", "ddtest", "test_name", "test"],
            "DDORRES": [
                "ddOrres",
                "dd_orres",
                "ddResult",
                "dd_result",
                "DDORRES",
                "ddorres",
                "result",
                "value",
            ],
            "DDDTC": ["ddDtc", "dd_dtc", "DDDTC", "dddtc", "death_date", "date"],
            "DDSPID": ["ddSpid", "dd_spid", "DDSPID", "ddspid", "spid"],
        },
        "flags": set(),
        "dtc": {"DDDTC"},
        "primary_dtc": "DDDTC",
        "topic_vars": ("DDTESTCD", "DDTEST"),
    },
    "CM": {
        "domain": "CM",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "CMSEQ",
            "CMTRT",
            "CMDECOD",
            "CMDOSE",
            "CMDOSU",
            "CMROUTE",
            "CMSTDTC",
            "CMENDTC",
            "CMINDC",
        ],
        "aliases": {
            "CMTRT": [
                "cmTerm",
                "cm_term",
                "CMTRT",
                "cmtrt",
                "medication",
                "medicationName",
                "drug_name",
                "cm_trt",
            ],
            "CMDECOD": ["cmDecod", "cm_decod", "CMDECOD", "cmdecod"],
            "CMDOSE": ["cmDose", "cm_dose", "CMDOSE", "cmdose", "dose"],
            "CMDOSU": ["cmDoseUnit", "cm_dose_unit", "CMDOSU", "cmdosu", "dose_unit", "unit"],
            "CMROUTE": ["cmRoute", "cm_route", "CMROUTE", "cmroute", "route"],
            "CMSTDTC": ["cmStartDate", "cm_start_date", "CMSTDTC", "cmstdtc", "start_date"],
            "CMENDTC": ["cmEndDate", "cm_end_date", "CMENDTC", "cmendtc", "end_date"],
            "CMINDC": ["cmIndication", "cm_indication", "CMINDC", "cmindc", "indication"],
        },
        "flags": set(),
        "dtc": {"CMSTDTC", "CMENDTC"},
        "primary_dtc": "CMSTDTC",
        "topic_vars": ("CMTRT",),
    },
    "DM": {
        "domain": "DM",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "SUBJID",
            "BRTHDTC",
            "AGE",
            "AGEU",
            "SEX",
            "RACE",
            "ETHNIC",
            "ARM",
        ],
        "aliases": {
            "SUBJID": ["subjid", "SUBJID", "subject_id", "subjectId", "subjectKey", "subject_key"],
            "BRTHDTC": [
                "brthdat",
                "birthDate",
                "birth_date",
                "BRTHDTC",
                "brthdtc",
                "date_of_birth",
                "dob",
                "DOB",
            ],
            "AGE": ["age", "AGE"],
            "AGEU": ["ageu", "age_unit", "AGEU"],
            "SEX": ["sex", "SEX", "gender"],
            "RACE": ["race", "RACE"],
            "ETHNIC": ["ethnic", "ethnicity", "ETHNIC"],
            "ARM": ["arm", "ARM", "treatment_arm", "armcd"],
        },
        "flags": set(),
        "dtc": {"BRTHDTC"},
        "primary_dtc": "BRTHDTC",
        "topic_vars": ("SUBJID",),
    },
    "VS": {
        "domain": "VS",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "VSSEQ",
            "VSTESTCD",
            "VSTEST",
            "VSORRES",
            "VSORRESU",
            "VSDTC",
        ],
        "aliases": {
            "VSTESTCD": ["vsTestCd", "vs_test_cd", "VSTESTCD", "vstestcd", "test_cd", "testcd"],
            "VSTEST": ["vsTest", "vs_test", "VSTEST", "vstest", "test_name", "test"],
            "VSORRES": ["vsResult", "vs_result", "VSORRES", "vsorres", "result"],
            "VSORRESU": ["vsUnit", "vs_unit", "VSORRESU", "vsorresu", "unit"],
            "VSDTC": ["vsDate", "vs_date", "VSDTC", "vsdtc", "date"],
        },
        "flags": set(),
        "dtc": {"VSDTC"},
        "primary_dtc": "VSDTC",
        "topic_vars": ("VSTESTCD", "VSTEST"),
    },
    "LB": {
        "domain": "LB",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "LBSEQ",
            "LBTESTCD",
            "LBTEST",
            "LBCAT",
            "LBORRES",
            "LBORRESU",
            "LBSTRESC",
            "LBSTRESN",
            "LBSTRESU",
            "LBNRIND",
            "LBDTC",
        ],
        "aliases": {
            "LBTESTCD": ["lbTestCd", "lb_test_cd", "LBTESTCD", "lbtestcd", "test_cd", "testcd"],
            "LBTEST": ["lbTest", "lb_test", "LBTEST", "lbtest", "test_name", "test"],
            "LBCAT": ["lbCategory", "lb_category", "LBCAT", "lbcat", "category"],
            "LBORRES": ["lbResult", "lb_result", "LBORRES", "lborres", "result"],
            "LBORRESU": ["lbUnit", "lb_unit", "LBORRESU", "lborresu", "unit"],
            "LBSTRESC": ["lbStdResultChar", "lb_std_result_char", "LBSTRESC", "lbstresc"],
            "LBSTRESN": ["lbStdResultNum", "lb_std_result_num", "LBSTRESN", "lbstresn"],
            "LBSTRESU": ["lbStdUnit", "lb_std_unit", "LBSTRESU", "lbstresu"],
            "LBNRIND": ["lbNormalRangeInd", "lb_normal_range_ind", "LBNRIND", "lbnrind"],
            "LBDTC": ["lbDate", "lb_date", "LBDTC", "lbdtc", "collection_date", "date"],
        },
        "flags": set(),
        "dtc": {"LBDTC"},
        "primary_dtc": "LBDTC",
        "topic_vars": ("LBTESTCD", "LBTEST"),
    },
    "EX": {
        "domain": "EX",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "EXSEQ",
            "EXTRT",
            "EXDOSE",
            "EXDOSU",
            "EXDOSFRM",
            "EXDOSFRQ",
            "EXROUTE",
            "EXSTDTC",
            "EXENDTC",
        ],
        "aliases": {
            "EXTRT": ["exTrt", "ex_trt", "EXTRT", "extrt", "study_drug", "treatment"],
            "EXDOSE": ["exDose", "ex_dose", "EXDOSE", "exdose", "dose"],
            "EXDOSU": ["exDoseUnit", "ex_dose_unit", "EXDOSU", "exdosu", "dose_unit", "unit"],
            "EXDOSFRM": ["exDoseForm", "ex_dose_form", "EXDOSFRM", "exdosfrm", "dose_form"],
            "EXDOSFRQ": ["exDoseFreq", "ex_dose_freq", "EXDOSFRQ", "exdosfrq", "frequency"],
            "EXROUTE": ["exRoute", "ex_route", "EXROUTE", "exroute", "route"],
            "EXSTDTC": ["exStartDate", "ex_start_date", "EXSTDTC", "exstdtc", "start_date"],
            "EXENDTC": ["exEndDate", "ex_end_date", "EXENDTC", "exendtc", "end_date"],
        },
        "flags": set(),
        "dtc": {"EXSTDTC", "EXENDTC"},
        "primary_dtc": "EXSTDTC",
        "topic_vars": ("EXTRT",),
    },
    "MH": {
        "domain": "MH",
        "variables": [
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            "MHSEQ",
            "MHTERM",
            "MHDECOD",
            "MHCAT",
            "MHPRESP",
            "MHOCCUR",
            "MHSTDTC",
            "MHENDTC",
            "MHENRF",
        ],
        "aliases": {
            "MHTERM": ["mhTerm", "mh_term", "MHTERM", "mhterm", "condition", "term"],
            "MHDECOD": ["mhDecod", "mh_decod", "MHDECOD", "mhdecod"],
            "MHCAT": ["mhCategory", "mh_category", "MHCAT", "mhcat", "category"],
            "MHPRESP": ["mhPresp", "mh_presp", "MHPRESP", "mhpresp"],
            "MHOCCUR": ["mhOccur", "mh_occur", "MHOCCUR", "mhoccur"],
            "MHSTDTC": ["mhStartDate", "mh_start_date", "MHSTDTC", "mhstdtc", "start_date"],
            "MHENDTC": ["mhEndDate", "mh_end_date", "MHENDTC", "mhendtc", "end_date"],
            "MHENRF": ["mhEnrf", "mh_enrf", "MHENRF", "mhenrf", "ongoing"],
        },
        "flags": {"MHPRESP", "MHOCCUR"},
        "dtc": {"MHSTDTC", "MHENDTC"},
        "primary_dtc": "MHSTDTC",
        "topic_vars": ("MHTERM",),
    },
}

_LEGACY_DD_DEVICE_SPEC: dict[str, Any] = {
    "domain": "DD",
    "variables": [
        "STUDYID",
        "DOMAIN",
        "USUBJID",
        "DDSEQ",
        "DDTERM",
        "DDCAT",
        "DDSER",
        "DDSTDTC",
    ],
    "aliases": {
        "DDTERM": ["ddTerm", "dd_term", "DDTERM", "ddterm", "deficiency_term", "term"],
        "DDCAT": ["ddCategory", "dd_category", "DDCAT", "ddcat", "category"],
        "DDSER": ["ddSerious", "dd_serious", "DDSER", "ddser", "serious"],
        "DDSTDTC": ["ddDate", "dd_date", "DDSTDTC", "ddstdtc", "deficiency_date", "date"],
        "DDSPID": ["ddSpid", "dd_spid", "DDSPID", "ddspid", "spid"],
    },
    "flags": {"DDSER"},
    "dtc": {"DDSTDTC"},
    "primary_dtc": "DDSTDTC",
    "topic_vars": ("DDTERM",),
}

_DOMAIN_NAME_ALIASES: dict[str, str] = {
    "AE": "AE",
    "ADVERSEEVENTS": "AE",
    "ADVERSEEVENT": "AE",
    "PD": "DV",
    "DV": "DV",
    "PROTOCOLDEVIATIONS": "DV",
    "PROTOCOLDEVIATION": "DV",
    "DE": "DE",
    "DEVICEEVENTS": "DE",
    "DEVICEEVENT": "DE",
    "DEVICEDEFICIENCIES": "DE",
    "DEVICEDEFICIENCY": "DE",
    "DD": "DD",
    "DEATHDETAILS": "DD",
    "DEATHDETAIL": "DD",
    "CM": "CM",
    "CONCOMITANTMEDICATIONS": "CM",
    "CONMEDS": "CM",
    "DM": "DM",
    "DEMOGRAPHICS": "DM",
    "DEMO": "DM",
    "VS": "VS",
    "VITALSIGNS": "VS",
    "VITALS": "VS",
    "LB": "LB",
    "LAB": "LB",
    "LABS": "LB",
    "LABORATORY": "LB",
    "EX": "EX",
    "EXPOSURE": "EX",
    "MH": "MH",
    "MEDICALHISTORY": "MH",
    "MEDHIST": "MH",
}

_GENERIC_ALIASES_EXCLUDED_FROM_GLOBAL_SDTM: frozenset[str] = frozenset(
    {
        "term",
        "severity",
        "serious",
        "start_date",
        "startdate",
        "end_date",
        "enddate",
        "outcome",
        "relationship",
        "causality",
        "action_taken",
        "category",
        "date",
        "status",
        "description",
        "unit",
        "dose",
        "dose_unit",
        "doseunit",
        "dose_form",
        "doseform",
        "frequency",
        "route",
        "indication",
        "test",
        "test_name",
        "testname",
        "test_cd",
        "testcd",
        "result",
        "collection_date",
        "collectiondate",
        "treatment",
        "study_drug",
        "studydrug",
        "condition",
        "ongoing",
    }
)

_METADATA_SDTM_KEYS: dict[str, str] = {
    "study_key": "STUDYID",
    "study_id": "STUDYID",
    "studyid": "STUDYID",
    "subject_key": "USUBJID",
    "usubjid": "USUBJID",
    "site_key": "SITEID",
    "site_id": "SITEID",
    "siteid": "SITEID",
    "visit_id": "VISITNUM",
    "visitnum": "VISITNUM",
    "visit_key": "VISIT",
    "domain": "DOMAIN",
}

_GLOBAL_UNAMBIGUOUS_SDTM_ALIASES: dict[str, str] = {}
for _dom_code, _dom_spec in SDTM_DOMAIN_SPECS.items():
    for _sdtm_var, _aliases in _dom_spec["aliases"].items():
        if _dom_code == "DM" and _sdtm_var == "SUBJID":
            continue
        for _alias in _aliases:
            _norm_alias = _normalize_key(_alias)
            if (
                _norm_alias
                and _norm_alias not in _GENERIC_ALIASES_EXCLUDED_FROM_GLOBAL_SDTM
                and _alias.lower() not in _GENERIC_ALIASES_EXCLUDED_FROM_GLOBAL_SDTM
            ):
                _GLOBAL_UNAMBIGUOUS_SDTM_ALIASES.setdefault(_norm_alias, _sdtm_var)

VALID_NAMING_CONVENTIONS: frozenset[str] = frozenset({"snake_case", "camelCase", "sdtm"})

_VAR_FIRST_CAP_RE = re.compile(r"(.)([A-Z][a-z]+)")
_VAR_ALL_CAP_RE = re.compile(r"([a-z0-9])([A-Z])")
_VAR_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]+")


@functools.lru_cache(maxsize=1024)
def _to_snake_identifier(name: str) -> str:
    """Convert camelCase, PascalCase, or separated variable names into snake_case."""
    cleaned = _VAR_NON_ALNUM_RE.sub("_", name).strip("_")
    if not cleaned:
        return ""
    s1 = _VAR_FIRST_CAP_RE.sub(r"\1_\2", cleaned)
    s2 = _VAR_ALL_CAP_RE.sub(r"\1_\2", s1)
    return re.sub(r"_+", "_", s2).lower()


def normalize_naming_convention(convention: str | None) -> str | None:
    """Validate and canonicalize a SinkConfig naming_convention value."""
    if convention is None:
        return None
    if not isinstance(convention, str):
        raise ValueError("naming_convention must be 'snake_case', 'camelCase', 'sdtm', or None")
    cleaned = convention.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower in {"snake_case", "snake"}:
        return "snake_case"
    if lower in {"camelcase", "camel_case", "camel"}:
        return "camelCase"
    if lower == "sdtm":
        return "sdtm"
    raise ValueError(
        f"Unsupported naming_convention '{convention}'. "
        "Expected one of: 'snake_case', 'camelCase', 'sdtm'."
    )


_SDTM_DOMAIN_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")
_SDTM_FORM_AFFIX_TOKENS: frozenset[str] = frozenset(
    {"F", "FORM", "FORMS", "CRF", "ECRF", "LOG", "PAGE"}
)


def _match_known_sdtm_domain(text: str | None) -> str:
    """Return canonical 2-letter SDTM domain if *text* matches a known domain or EDC form alias."""
    if not text or not isinstance(text, str) or not text.strip():
        return ""
    upper = text.strip().upper()
    compact = _SDTM_DOMAIN_NON_ALNUM_RE.sub("", upper)
    if not compact:
        return ""
    if compact in _DOMAIN_NAME_ALIASES:
        return _DOMAIN_NAME_ALIASES[compact]
    if compact in SDTM_DOMAIN_SPECS:
        return compact

    raw_tokens = [tok for tok in _SDTM_DOMAIN_NON_ALNUM_RE.split(upper) if tok]
    core_tokens = [
        tok for tok in raw_tokens if tok not in _SDTM_FORM_AFFIX_TOKENS and not tok.isdigit()
    ]
    if not core_tokens:
        return ""

    joined_core = "".join(core_tokens)
    if joined_core in _DOMAIN_NAME_ALIASES:
        return _DOMAIN_NAME_ALIASES[joined_core]
    if joined_core in SDTM_DOMAIN_SPECS:
        return joined_core

    if len(core_tokens) == 1:
        tok = core_tokens[0]
        stripped_digits = tok.rstrip("0123456789")
        if stripped_digits:
            if stripped_digits in _DOMAIN_NAME_ALIASES:
                return _DOMAIN_NAME_ALIASES[stripped_digits]
            if stripped_digits in SDTM_DOMAIN_SPECS:
                return stripped_digits
        return ""

    # Multi-token forms only match full multi-letter (>2 char) domain names, never 2-letter codes/aliases.
    for tok in core_tokens:
        cand = tok.rstrip("0123456789") or tok
        if len(cand) > 2 and cand in _DOMAIN_NAME_ALIASES:
            return _DOMAIN_NAME_ALIASES[cand]
    return ""


@functools.lru_cache(maxsize=1024)
def _resolve_sdtm_domain_str(domain: str) -> str:
    if not domain.strip():
        return ""
    known = _match_known_sdtm_domain(domain)
    if known:
        return known
    upper = domain.strip().upper()
    compact = _SDTM_DOMAIN_NON_ALNUM_RE.sub("", upper)
    if not compact:
        return ""
    return compact.lstrip("0123456789")


def resolve_sdtm_domain(domain: str | None, *, fallback: str = "AE") -> str:
    """Canonicalize an SDTM domain code or form/domain alias (e.g. 'PD' -> 'DV')."""
    if not domain or not isinstance(domain, str):
        return fallback
    resolved = _resolve_sdtm_domain_str(domain)
    return resolved if resolved else fallback


def validate_sdtm_domain(domain: str | None, *, allow_custom: bool = False) -> str:
    """Validate and canonicalize an explicit SDTM domain code or alias.

    Checks *domain* against ``SDTM_DOMAIN_SPECS`` and ``_DOMAIN_NAME_ALIASES`` via
    ``_match_known_sdtm_domain`` (preserving case-insensitive matching and aliases
    such as ``'pd'`` -> ``'DV'``). Raises :class:`ValueError` listing the 10
    supported SDTM domain codes when an unknown domain is provided unless
    ``allow_custom=True``.
    """
    if not isinstance(domain, str) or not domain.strip():
        raise ValueError("sdtm_domain must be a non-empty string when provided")

    known = _match_known_sdtm_domain(domain)
    if known:
        return known

    if allow_custom:
        custom = _resolve_sdtm_domain_str(domain)
        if not custom:
            raise ValueError(
                f"Invalid custom SDTM domain {domain!r}: must contain at least one letter."
            )
        return custom

    supported = ", ".join(sorted(SDTM_DOMAIN_SPECS))
    raise ValueError(
        f"Unknown SDTM domain {domain!r}. Supported SDTM domains: {supported}. "
        "Pass allow_custom_sdtm_domain=True (SDK) or --allow-custom-sdtm-domain (CLI) "
        "to allow custom domains."
    )


def _extract_study_config_form_domains(
    *,
    study_config: Any | None = None,
    mappings: Iterable[Any] | None = None,
    study_key: str | None = None,
) -> dict[str, str]:
    """Extract normalized ``source_form_key -> SDTM domain`` lookup from ``StudyConfiguration``."""
    resolved_cfg = study_config
    if resolved_cfg is None and mappings is None and study_key:
        from imednet.integrations.enrichment import resolve_study_configuration

        resolved_cfg = resolve_study_configuration(study_key)

    raw_mappings: Iterable[Any] = ()
    if mappings is not None:
        raw_mappings = mappings
    elif resolved_cfg is not None:
        raw_mappings = getattr(resolved_cfg, "mappings", None) or ()

    lookup: dict[str, str] = {}
    for rule in raw_mappings:
        if isinstance(rule, Mapping):
            raw_fk = rule.get("source_form_key") or rule.get("sourceFormKey")
            raw_dom = rule.get("domain") or rule.get("DOMAIN")
        else:
            raw_fk = getattr(rule, "source_form_key", None) or getattr(rule, "sourceFormKey", None)
            raw_dom = getattr(rule, "domain", None) or getattr(rule, "DOMAIN", None)
        if not raw_fk or not raw_dom:
            continue
        fk_str = str(raw_fk).strip()
        dom_str = resolve_sdtm_domain(str(raw_dom), fallback="")
        if not fk_str or not dom_str:
            continue
        lookup.setdefault(fk_str, dom_str)
        lookup.setdefault(fk_str.upper(), dom_str)
        lookup.setdefault(fk_str.lower(), dom_str)
        collapsed = _collapse_alnum_key(fk_str)
        if collapsed:
            lookup.setdefault(f"__alnum__:{collapsed}", dom_str)
    return lookup


def _lookup_configured_form_domain(
    candidate: Any,
    cfg_lookup: Mapping[str, str],
) -> str:
    """Resolve *candidate* against pre-extracted ``StudyConfiguration`` form mappings."""
    if not candidate or not cfg_lookup:
        return ""
    text = str(candidate).strip()
    if not text:
        return ""
    for probe in (text, text.upper(), text.lower(), f"__alnum__:{_collapse_alnum_key(text)}"):
        if probe in cfg_lookup:
            return cfg_lookup[probe]
    return ""


def _coerce_form_id_int(raw_fid: Any) -> int | None:
    if isinstance(raw_fid, bool) or raw_fid is None:
        return None
    if isinstance(raw_fid, int):
        return raw_fid if raw_fid > 0 else None
    if isinstance(raw_fid, str):
        s = raw_fid.strip()
        if s and s.isdigit():
            parsed = int(s)
            return parsed if parsed > 0 else None
    return None


def extract_record_form_ref(rec: Any) -> tuple[int | None, str | None]:
    """Extract ``(form_id, form_key)`` from a ``Record`` model or dictionary."""
    if isinstance(rec, Mapping):
        raw_fid = rec.get("formId") if "formId" in rec else rec.get("form_id")
        raw_fk = rec.get("formKey") or rec.get("form_key")
    else:
        raw_fid = getattr(rec, "form_id", None)
        if raw_fid is None:
            raw_fid = getattr(rec, "formId", None)
        raw_fk = getattr(rec, "form_key", None) or getattr(rec, "formKey", None)
    fid = _coerce_form_id_int(raw_fid)
    fk = (
        str(raw_fk).strip()
        if isinstance(raw_fk, str)
        else (str(raw_fk).strip() if raw_fk else None)
    )
    return fid, fk or None


def resolve_form_sdtm_domain(
    form: Any,
    *,
    study_config: Any | None = None,
    mappings: Iterable[Any] | None = None,
    study_key: str | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
    fallback: str = "AE",
    _cfg_lookup: Mapping[str, str] | None = None,
) -> str:
    """Resolve the canonical SDTM domain for a ``Form``, mapping dict, or form key/name string."""
    if form is None:
        return fallback

    fid: int | None = None
    fkey: str | None = None
    fname: str | None = None
    explicit_dom: str | None = None

    if isinstance(form, str):
        fkey = form.strip() or None
    elif isinstance(form, Mapping):
        raw_fid = form.get("formId") if "formId" in form else form.get("form_id")
        fid = _coerce_form_id_int(raw_fid)
        raw_fk = form.get("formKey") or form.get("form_key")
        fkey = str(raw_fk).strip() if raw_fk else None
        raw_fn = form.get("formName") or form.get("form_name")
        fname = str(raw_fn).strip() if raw_fn else None
        raw_dom = form.get("domain") or form.get("DOMAIN")
        explicit_dom = str(raw_dom).strip() if raw_dom else None
    else:
        raw_fid = getattr(form, "form_id", None)
        if raw_fid is None:
            raw_fid = getattr(form, "formId", None)
        fid = _coerce_form_id_int(raw_fid)
        raw_fk = getattr(form, "form_key", None) or getattr(form, "formKey", None)
        fkey = str(raw_fk).strip() if raw_fk else None
        raw_fn = getattr(form, "form_name", None) or getattr(form, "formName", None)
        fname = str(raw_fn).strip() if raw_fn else None
        raw_dom = getattr(form, "domain", None) or getattr(form, "DOMAIN", None)
        explicit_dom = str(raw_dom).strip() if isinstance(raw_dom, str) and raw_dom else None

    if explicit_dom:
        resolved_explicit = resolve_sdtm_domain(explicit_dom, fallback="")
        if resolved_explicit:
            return resolved_explicit

    if form_domain_map:
        if fid is not None:
            for cand_fid in (fid, str(fid)):
                if cand_fid in form_domain_map:
                    mapped = resolve_sdtm_domain(form_domain_map[cand_fid], fallback="")
                    if mapped:
                        return mapped
        if fkey:
            for cand_k in (fkey, fkey.upper(), fkey.lower()):
                if cand_k in form_domain_map:
                    mapped = resolve_sdtm_domain(form_domain_map[cand_k], fallback="")
                    if mapped:
                        return mapped

    cfg_lookup = (
        _cfg_lookup
        if _cfg_lookup is not None
        else _extract_study_config_form_domains(
            study_config=study_config,
            mappings=mappings,
            study_key=study_key,
        )
    )
    if cfg_lookup:
        for cand in (fkey, fname):
            cfg_dom = _lookup_configured_form_domain(cand, cfg_lookup)
            if cfg_dom:
                return cfg_dom

    for cand in (fkey, fname):
        known = _match_known_sdtm_domain(cand)
        if known:
            return known

    if isinstance(form, BaseModel):
        model_dom_map = {
            "AdverseEvent": "AE",
            "ProtocolDeviation": "DV",
            "DeviceDeficiency": "DE",
            "Demographics": "DM",
            "VitalSign": "VS",
            "VitalSigns": "VS",
        }
        mapped_model_dom = model_dom_map.get(type(form).__name__)
        if mapped_model_dom:
            return mapped_model_dom

    return fallback


def build_form_sdtm_domain_map(
    forms: Iterable[Any] | None = None,
    *,
    study_config: Any | None = None,
    mappings: Iterable[Any] | None = None,
    study_key: str | None = None,
) -> dict[Any, str]:
    """Build a ``{form_id / form_key: SDTM_DOMAIN}`` map from ``Form`` metadata & ``StudyConfiguration``."""
    cfg_lookup = _extract_study_config_form_domains(
        study_config=study_config,
        mappings=mappings,
        study_key=study_key,
    )
    mapping: dict[Any, str] = {
        k: v for k, v in cfg_lookup.items() if not k.startswith("__alnum__:")
    }
    if forms is None:
        return mapping

    for f in forms:
        if isinstance(f, Mapping):
            raw_fid = f.get("formId") if "formId" in f else f.get("form_id")
            raw_fk = f.get("formKey") or f.get("form_key")
        else:
            raw_fid = getattr(f, "form_id", None)
            if raw_fid is None:
                raw_fid = getattr(f, "formId", None)
            raw_fk = getattr(f, "form_key", None) or getattr(f, "formKey", None)

        dom = resolve_form_sdtm_domain(f, _cfg_lookup=cfg_lookup, fallback="")
        if not dom:
            continue
        coerced_fid = _coerce_form_id_int(raw_fid)
        if coerced_fid is not None:
            mapping[coerced_fid] = dom
        if raw_fk:
            fk_str = str(raw_fk).strip()
            if fk_str:
                mapping[fk_str] = dom
                mapping[fk_str.upper()] = dom
                mapping[fk_str.lower()] = dom
    return mapping


def filter_forms_by_sdtm_domain(
    forms: Iterable[Any],
    domain: str | None,
    *,
    study_config: Any | None = None,
    mappings: Iterable[Any] | None = None,
    study_key: str | None = None,
) -> list[Any]:
    """Return forms whose resolved SDTM domain matches ``domain``."""
    if domain is None or not str(domain).strip():
        return list(forms)
    target = resolve_sdtm_domain(domain, fallback="")
    if not target:
        return []
    cfg_lookup = _extract_study_config_form_domains(
        study_config=study_config,
        mappings=mappings,
        study_key=study_key,
    )
    matched: list[Any] = []
    for f in forms:
        dom = resolve_form_sdtm_domain(f, _cfg_lookup=cfg_lookup, fallback="")
        if not dom:
            raw_fk = (
                f.get("formKey") or f.get("form_key")
                if isinstance(f, Mapping)
                else getattr(f, "form_key", None) or getattr(f, "formKey", None)
            )
            if raw_fk:
                dom = resolve_sdtm_domain(str(raw_fk), fallback="")
        if dom == target:
            matched.append(f)
    return matched


def record_matches_sdtm_domain(
    rec: Any,
    domain: str,
    form_domain_map: Mapping[Any, str] | None = None,
    *,
    study_config: Any | None = None,
    mappings: Iterable[Any] | None = None,
    study_key: str | None = None,
) -> bool:
    """Return True when ``rec`` belongs to ``domain`` (via Form map, ``StudyConfiguration``, or key)."""
    target = resolve_sdtm_domain(domain, fallback="")
    if not target:
        return True

    if isinstance(rec, Mapping):
        raw_dom = rec.get("DOMAIN") or rec.get("domain")
    else:
        raw_dom = getattr(rec, "domain", None) or getattr(rec, "DOMAIN", None)
    if isinstance(raw_dom, str) and raw_dom.strip():
        return resolve_sdtm_domain(raw_dom, fallback="") == target

    fid, fk = extract_record_form_ref(rec)
    if form_domain_map:
        if fid is not None:
            for cand_fid in (fid, str(fid)):
                if cand_fid in form_domain_map:
                    return resolve_sdtm_domain(form_domain_map[cand_fid], fallback="") == target
        if fk:
            mapped_fk = (
                form_domain_map.get(fk)
                or form_domain_map.get(fk.upper())
                or form_domain_map.get(fk.lower())
            )
            if mapped_fk:
                return mapped_fk == target

    if fk and (study_config is not None or mappings is not None or study_key is not None):
        cfg_lookup = _extract_study_config_form_domains(
            study_config=study_config,
            mappings=mappings,
            study_key=study_key,
        )
        cfg_dom = _lookup_configured_form_domain(fk, cfg_lookup)
        if cfg_dom:
            return cfg_dom == target

    if fk:
        known_fk = _match_known_sdtm_domain(fk)
        if known_fk:
            return known_fk == target
        return resolve_sdtm_domain(fk, fallback="") == target

    if form_domain_map and fid is not None:
        has_int_keys = any(isinstance(k, int) and not isinstance(k, bool) for k in form_domain_map)
        if has_int_keys:
            return False
    return True


def merge_form_ids_into_record_filter(
    record_filter: Any,
    form_ids: Sequence[Any] | None,
) -> Any:
    """Merge domain-matched ``formId`` values into an ``sdk.records.list`` filter."""
    if form_ids is None:
        return record_filter
    clean_ids: list[int] = []
    seen_ids: set[int] = set()
    for item in form_ids:
        coerced = _coerce_form_id_int(item)
        if coerced is None:
            if isinstance(item, Mapping):
                coerced = _coerce_form_id_int(
                    item.get("formId") if "formId" in item else item.get("form_id")
                )
            else:
                coerced = _coerce_form_id_int(
                    getattr(item, "form_id", None)
                    if getattr(item, "form_id", None) is not None
                    else getattr(item, "formId", None)
                )
        if coerced is not None and coerced not in seen_ids:
            seen_ids.add(coerced)
            clean_ids.append(coerced)

    if not clean_ids and len(form_ids) > 0:
        return record_filter

    form_val: Any = clean_ids[0] if len(clean_ids) == 1 else list(clean_ids)
    if record_filter is None:
        return {"formId": form_val}
    if isinstance(record_filter, str):
        return {"formId": form_val, "filter": record_filter}
    if isinstance(record_filter, Mapping):
        merged = dict(record_filter)
        existing = merged.get("formId")
        if existing is None and "form_id" in merged:
            existing = merged.pop("form_id")
        if existing is None:
            merged["formId"] = form_val
            return merged
        existing_int = _coerce_form_id_int(existing)
        if existing_int is not None:
            existing_set = {existing_int}
        elif isinstance(existing, Iterable) and not isinstance(existing, (str, bytes)):
            existing_set = {cid for x in existing if (cid := _coerce_form_id_int(x)) is not None}
        else:
            existing_set = None
        if existing_set is not None:
            intersected = [fid for fid in clean_ids if fid in existing_set]
            merged["formId"] = intersected[0] if len(intersected) == 1 else intersected
        else:
            merged["formId"] = form_val
        return merged
    if isinstance(record_filter, Sequence):
        return {"formId": form_val, "filter": ";".join(str(x) for x in record_filter)}
    return {"formId": form_val}


def format_variable_name(
    name: str,
    convention: str | None,
    *,
    domain: str | None = None,
    is_metadata: bool = False,
) -> str:
    """Format a metadata or clinical variable key using ``convention``.

    Supported conventions: ``None`` (unchanged), ``"snake_case"``, ``"camelCase"``, ``"sdtm"``.
    """
    canonical_conv = normalize_naming_convention(convention)
    if canonical_conv is None or not name:
        return name

    snake = _to_snake_identifier(name)
    if not snake:
        return name

    if canonical_conv == "snake_case":
        return snake

    if canonical_conv == "camelCase":
        parts = [p for p in snake.split("_") if p]
        if not parts:
            return name
        return parts[0] + "".join(part.capitalize() for part in parts[1:])

    # canonical_conv == "sdtm"
    if is_metadata:
        if snake in _METADATA_SDTM_KEYS:
            return _METADATA_SDTM_KEYS[snake]
        return snake.upper()
    if snake in _METADATA_SDTM_KEYS and name in {
        "studyKey",
        "study_key",
        "STUDYID",
        "subjectKey",
        "subject_key",
        "USUBJID",
    }:
        return _METADATA_SDTM_KEYS[snake]
    compact_norm = _normalize_key(name)
    if domain:
        dom = resolve_sdtm_domain(domain)
        spec = SDTM_DOMAIN_SPECS.get(dom)
        if spec is not None:
            for sdtm_var, aliases in spec["aliases"].items():
                if name == sdtm_var or any(_normalize_key(a) == compact_norm for a in aliases):
                    return str(sdtm_var)
    if compact_norm in _GLOBAL_UNAMBIGUOUS_SDTM_ALIASES:
        return _GLOBAL_UNAMBIGUOUS_SDTM_ALIASES[compact_norm]
    return re.sub(r"[^A-Za-z0-9]", "", snake).upper()


_NESTED_SEGMENT_RE = re.compile(r"^([^\[\]]+?)((?:\[\d+\])*)$")


def format_nested_variable_name(
    name: str,
    convention: str | None,
    *,
    domain: str | None = None,
) -> str:
    """Format a flat or dotted/indexed nested clinical variable key using ``convention``."""
    canonical_conv = normalize_naming_convention(convention)
    if canonical_conv is None or not name:
        return name

    raw_parts = name.split(".")
    if len(raw_parts) == 1 and "[" not in name:
        return format_variable_name(name, canonical_conv, domain=domain)

    parsed: list[tuple[str, str]] = []
    for part in raw_parts:
        if not part:
            continue
        match = _NESTED_SEGMENT_RE.match(part)
        if match is not None:
            parsed.append((match.group(1), match.group(2)))
        else:
            parsed.append((part, ""))

    if not parsed:
        return format_variable_name(name, canonical_conv, domain=domain)

    formatted_parts: list[str] = []
    for idx, (base, indices) in enumerate(parsed):
        idx_suffix = indices.replace("[", "_").replace("]", "") if indices else ""
        if canonical_conv == "snake_case":
            conv_base = _to_snake_identifier(base) or base
            formatted_parts.append(f"{conv_base}{idx_suffix}")
        elif canonical_conv == "camelCase":
            conv_base = format_variable_name(base, "camelCase")
            if idx > 0 and conv_base:
                conv_base = conv_base[0].upper() + conv_base[1:]
            formatted_parts.append(f"{conv_base}{idx_suffix}")
        else:
            seg_dom = domain if idx == len(parsed) - 1 else None
            conv_base = format_variable_name(base, "sdtm", domain=seg_dom)
            formatted_parts.append(f"{conv_base}{idx_suffix}")

    if canonical_conv == "camelCase":
        return "".join(formatted_parts)
    return "_".join(formatted_parts)


def prefix_colliding_variable_name(
    col: str,
    metadata_lower: AbstractSet[str] = frozenset(),
    *,
    convention: str | None = None,
    used_lower: set[str] | None = None,
) -> str:
    """Prefix metadata collisions with ``var_``/``VAR_`` and disambiguate case-insensitive duplicates."""
    canonical_conv = normalize_naming_convention(convention)
    prefix = "VAR_" if canonical_conv == "sdtm" else "var_"
    candidate = f"{prefix}{col}" if col.lower() in metadata_lower else col
    if used_lower is not None:
        if candidate.lower() in used_lower:
            suffix = 2
            while True:
                disambiguated = f"{candidate}_{suffix}"
                if (
                    disambiguated.lower() not in used_lower
                    and disambiguated.lower() not in metadata_lower
                ):
                    candidate = disambiguated
                    break
                suffix += 1
        used_lower.add(candidate.lower())
    return candidate


def _get_case_insensitive_sdtm_value(row: Mapping[str, Any], key_upper: str) -> Any:
    """Return value for *key_upper* from *row* matching exact uppercase, lowercase, or case-insensitive key.

    Null markers such as ``NaN`` (used by pandas 3 for missing text) are returned as ``None``.
    """
    if key_upper in row:
        return _none_if_missing(row[key_upper])
    key_lower = key_upper.lower()
    if key_lower in row:
        return _none_if_missing(row[key_lower])
    for k, v in row.items():
        if isinstance(k, str) and k.upper() == key_upper:
            return _none_if_missing(v)
    return None


def extract_sdtm_composite_key(
    row: Mapping[str, Any],
) -> tuple[str, str, str, str | None, int | None] | None:
    """Return ``(STUDYID, DOMAIN, USUBJID, seq_col, seq_val)`` for a transformed SDTM row."""
    study_id = _get_case_insensitive_sdtm_value(row, "STUDYID")
    domain = _get_case_insensitive_sdtm_value(row, "DOMAIN")
    usubjid = _get_case_insensitive_sdtm_value(row, "USUBJID")
    if study_id is None or domain is None or usubjid is None:
        return None
    dom_str = str(domain).strip().upper()
    usubjid_str = str(usubjid).strip()
    if not dom_str or not usubjid_str:
        return None
    if dom_str == "DM":
        return (str(study_id), "DM", usubjid_str, None, None)
    seq_col = f"{dom_str}SEQ"
    raw_seq = _get_case_insensitive_sdtm_value(row, seq_col)
    if raw_seq is None:
        for cand_col, cand_val in row.items():
            cand_str = str(cand_col)
            cand_upper = cand_str.upper()
            if cand_upper.endswith("SEQ") and cand_upper != "DMSEQ" and cand_val is not None:
                seq_col = cand_upper
                raw_seq = cand_val
                break
    if raw_seq is None or isinstance(raw_seq, bool):
        return (str(study_id), dom_str, usubjid_str, seq_col, None)
    try:
        seq_val = int(raw_seq)
    except (TypeError, ValueError):
        try:
            as_float = float(raw_seq)
        except (TypeError, ValueError):
            return (str(study_id), dom_str, usubjid_str, seq_col, None)
        if math.isnan(as_float) or math.isinf(as_float) or not as_float.is_integer():
            return (str(study_id), dom_str, usubjid_str, seq_col, None)
        seq_val = int(as_float)
    return (str(study_id), dom_str, usubjid_str, seq_col, seq_val)


def _is_missing_sdtm_value(val: Any) -> bool:
    """Return True when *val* represents a null/missing scalar in an SDTM row."""
    if val is None:
        return True
    if isinstance(val, float):
        return math.isnan(val)
    if isinstance(val, (str, int, bool, list, tuple, dict, set)):
        return False
    if pd is not None:
        if val is pd.NA:
            return True
        try:
            return bool(pd.isna(val))
        except (TypeError, ValueError):
            return False
    return False


def _none_if_missing(val: Any) -> Any:
    """Return ``None`` for null SDTM scalars, otherwise *val* unchanged."""
    return None if _is_missing_sdtm_value(val) else val


_STANDARD_DM_UPPER_KEYS: frozenset[str] = frozenset(
    {
        "STUDYID",
        "DOMAIN",
        "USUBJID",
        "SUBJID",
        "RFSTDTC",
        "RFENDTC",
        "SITEID",
        "BRTHDTC",
        "AGE",
        "AGEU",
        "SEX",
        "RACE",
        "ETHNIC",
        "ARMCD",
        "ARM",
        "COUNTRY",
        "DMDTC",
        "VISITNUM",
        "VISIT",
        "RECORD_ID",
    }
)


def _canonical_dm_row_key(key: str, key_by_upper: dict[str, str]) -> str:
    """Resolve canonical output key for a DM row field, promoting standard CDISC variables to uppercase."""
    key_upper = key.upper()
    if key_upper in _STANDARD_DM_UPPER_KEYS:
        prev = key_by_upper.get(key_upper)
        if prev is not None and prev != key_upper:
            key_by_upper[key_upper] = key_upper
        else:
            key_by_upper.setdefault(key_upper, key_upper)
        return key_upper
    existing = key_by_upper.get(key_upper)
    if existing is not None:
        if key == key_upper and existing != key_upper:
            key_by_upper[key_upper] = key_upper
            return key_upper
        return existing
    key_by_upper[key_upper] = key
    return key


def coalesce_sdtm_dm_row(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
    *,
    prefer_record_id: bool = False,
) -> dict[str, Any]:
    """Coalesce non-null Subject attributes across two SDTM ``DM`` row mappings."""
    merged: dict[str, Any] = {}
    key_by_upper: dict[str, str] = {}
    for raw_k, v in existing.items():
        k_str = str(raw_k)
        prev_key = key_by_upper.get(k_str.upper())
        canon_k = _canonical_dm_row_key(k_str, key_by_upper)
        if prev_key is not None and prev_key != canon_k and prev_key in merged:
            prev_val = merged.pop(prev_key)
            if prev_val is not None:
                merged[canon_k] = prev_val
        clean_v = None if _is_missing_sdtm_value(v) else v
        if canon_k not in merged or (
            clean_v is not None and merged.get(canon_k) != _MASKED_SENTINEL
        ):
            merged[canon_k] = clean_v

    for raw_k, v in incoming.items():
        k_str = str(raw_k)
        prev_key = key_by_upper.get(k_str.upper())
        canon_k = _canonical_dm_row_key(k_str, key_by_upper)
        if prev_key is not None and prev_key != canon_k and prev_key in merged:
            merged[canon_k] = merged.pop(prev_key)
        if not _is_missing_sdtm_value(v):
            if merged.get(canon_k) != _MASKED_SENTINEL:
                merged[canon_k] = v
        elif canon_k not in merged and (prefer_record_id or canon_k.upper() != "RECORD_ID"):
            merged[canon_k] = None
    return merged


def _normalize_sdtm_dedup_token(val: Any, *, uppercase: bool = False) -> str | None:
    """Normalize an SDTM deduplication key component, rejecting null, boolean, NaN, or blank values."""
    if _is_missing_sdtm_value(val) or isinstance(val, bool):
        return None
    if isinstance(val, int):
        text = str(val)
    elif isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        text = str(int(val)) if val.is_integer() else str(val)
    elif isinstance(val, str):
        text = val.strip()
    else:
        text = str(val).strip()
    if not text:
        return None
    return text.upper() if uppercase else text


def _build_non_dm_record_dedup_key(row: Mapping[str, Any]) -> tuple[Any, ...] | None:
    """Build a normalized ``prefer_record_id`` deduplication key for a non-DM SDTM row."""
    rec_id_val = _normalize_sdtm_dedup_token(_get_case_insensitive_sdtm_value(row, "RECORD_ID"))
    if rec_id_val is None:
        return None
    study_val = _normalize_sdtm_dedup_token(_get_case_insensitive_sdtm_value(row, "STUDYID"))
    domain_val = _normalize_sdtm_dedup_token(
        _get_case_insensitive_sdtm_value(row, "DOMAIN"),
        uppercase=True,
    )
    if domain_val is None:
        rdomain_val = _normalize_sdtm_dedup_token(
            _get_case_insensitive_sdtm_value(row, "RDOMAIN"),
            uppercase=True,
        )
        if rdomain_val is not None:
            domain_val = f"SUPP{rdomain_val}"
    qualifier_val: str | None = None
    if domain_val is not None:
        qualifier_col = "QNAM" if domain_val.startswith("SUPP") else f"{domain_val}TESTCD"
        qualifier_val = _normalize_sdtm_dedup_token(
            _get_case_insensitive_sdtm_value(row, qualifier_col),
            uppercase=True,
        )
    return ("__REC__", study_val, domain_val, rec_id_val, qualifier_val)


def deduplicate_sdtm_rows(
    rows: Sequence[dict[str, Any]],
    *,
    prefer_record_id: bool = False,
) -> list[dict[str, Any]]:
    """Deduplicate transformed SDTM rows and coalesce non-null ``DM`` attributes per Subject."""
    if not rows:
        return []
    if len(rows) == 1:
        only = rows[0]
        comp_only = extract_sdtm_composite_key(only)
        if (
            comp_only is not None
            and comp_only[1] == "DM"
            and any(
                isinstance(k, str) and k.upper() in _STANDARD_DM_UPPER_KEYS and k != k.upper()
                for k in only
            )
        ):
            return [coalesce_sdtm_dm_row({}, only, prefer_record_id=prefer_record_id)]
        return [only]
    dedup_index: dict[tuple[Any, ...], int] = {}
    ordered_rows: list[dict[str, Any] | None] = []
    for row in rows:
        comp = extract_sdtm_composite_key(row)
        if comp is not None and comp[1] == "DM":
            dm_key: tuple[Any, ...] = ("__DM__", comp[0], comp[2])
            if dm_key in dedup_index:
                prev_idx = dedup_index[dm_key]
                prev_row = ordered_rows[prev_idx]
                merged_dm = (
                    coalesce_sdtm_dm_row(prev_row, row, prefer_record_id=prefer_record_id)
                    if prev_row is not None
                    else coalesce_sdtm_dm_row({}, row, prefer_record_id=prefer_record_id)
                )
                ordered_rows[prev_idx] = None
                dedup_index[dm_key] = len(ordered_rows)
                ordered_rows.append(merged_dm)
            else:
                norm_dm = (
                    coalesce_sdtm_dm_row({}, row, prefer_record_id=prefer_record_id)
                    if any(
                        isinstance(k, str)
                        and k.upper() in _STANDARD_DM_UPPER_KEYS
                        and k != k.upper()
                        for k in row
                    )
                    else row
                )
                dedup_index[dm_key] = len(ordered_rows)
                ordered_rows.append(norm_dm)
            continue
        rec_key = _build_non_dm_record_dedup_key(row) if prefer_record_id else None
        if rec_key is not None:
            if rec_key in dedup_index:
                ordered_rows[dedup_index[rec_key]] = None
            dedup_index[rec_key] = len(ordered_rows)
            ordered_rows.append(row)
            continue
        if comp is None or comp[4] is None:
            ordered_rows.append(row)
            continue
        if comp in dedup_index:
            ordered_rows[dedup_index[comp]] = None
        dedup_index[comp] = len(ordered_rows)
        ordered_rows.append(row)
    return [r for r in ordered_rows if r is not None]


def normalize_sdtm_dataframe_columns(
    df: pd.DataFrame,
    *,
    domain: str,
    naming_convention: str | None = None,
) -> pd.DataFrame:
    """Enforce uppercase CDISC SDTM column names and coalesce case-colliding columns."""
    canonical_conv = normalize_naming_convention(naming_convention)
    if len(df.columns) == 0:
        return df
    dom_clean = resolve_sdtm_domain(domain)
    std_vars_upper = {v.upper() for v in get_sdtm_domain_variables(dom_clean)} | {
        "STUDYID",
        "DOMAIN",
        "USUBJID",
        f"{dom_clean}SEQ",
        "RECORD_ID",
        "VISITNUM",
        "VISIT",
        "SITEID",
    }
    has_case_collision = len({str(c).upper() for c in df.columns}) < len(df.columns)
    has_lowercase_std = any(
        str(c).upper() in std_vars_upper and str(c) != str(c).upper() for c in df.columns
    )
    if canonical_conv is None and not has_case_collision and not has_lowercase_std:
        return df

    target_names: list[str] = []
    for col in df.columns:
        col_s = str(col)
        col_upper = col_s.upper()
        if col_upper in std_vars_upper:
            target_names.append(col_upper)
        elif canonical_conv is not None:
            formatted = format_variable_name(
                col_s,
                "sdtm",
                domain=dom_clean,
                is_metadata=False,
            )
            target_names.append(formatted.upper() if formatted else col_upper)
        else:
            target_names.append(col_s)

    if len(set(target_names)) == len(target_names) and len(
        {n.upper() for n in target_names}
    ) == len(target_names):
        if list(df.columns) == target_names:
            return df
        out = df.copy()
        out.columns = pd.Index(target_names)
        if df.attrs.get("imednet_sdtm_redacted"):
            out.attrs["imednet_sdtm_redacted"] = True
        return out

    coalesced_series: dict[str, pd.Series] = {}
    canonical_name_by_upper: dict[str, str] = {}
    ordered_upper: list[str] = []
    for pos, target in enumerate(target_names):
        t_upper = target.upper()
        series = df.iloc[:, pos]
        if t_upper not in canonical_name_by_upper:
            canonical_name_by_upper[t_upper] = (
                t_upper if (canonical_conv is not None or t_upper in std_vars_upper) else target
            )
            ordered_upper.append(t_upper)
            coalesced_series[t_upper] = series.copy()
        else:
            if target == t_upper:
                canonical_name_by_upper[t_upper] = t_upper
            prev_series = coalesced_series[t_upper]
            coalesced_series[t_upper] = series.where(series.notna(), prev_series)

    out = pd.DataFrame(
        {canonical_name_by_upper[u]: coalesced_series[u] for u in ordered_upper},
        index=df.index,
    )
    if df.attrs.get("imednet_sdtm_redacted"):
        out.attrs["imednet_sdtm_redacted"] = True
    return out


_BASE_SDTM_CONSUMED_KEYS: frozenset[str] = frozenset(
    {
        "USUBJID",
        "subject_key",
        "subject_id",
        "subject_oid",
        "study_key",
        "study_id",
        "STUDYID",
        "DOMAIN",
        "record_id",
        "record_oid",
        "record_type",
        "record_status",
        "parent_record_id",
        "program_key",
        "form_id",
        "form_key",
        "form_name",
        "interval_id",
        "interval_name",
        "site_id",
        "site_name",
        "visit_id",
        "deleted",
        "is_deleted",
        "date_created",
        "date_modified",
        "last_updated",
        "keywords",
        "record_data",
    }
)

_BASE_SDTM_EXACT_CONSUMED_KEYS: frozenset[str] = _BASE_SDTM_CONSUMED_KEYS | frozenset(
    {
        "usubjid",
        "subjectKey",
        "subjectId",
        "subjectOid",
        "studyKey",
        "domain",
        "recordId",
        "recordOid",
        "recordType",
        "recordStatus",
        "parentRecordId",
        "programKey",
        "formId",
        "formKey",
        "formName",
        "intervalId",
        "intervalName",
        "siteId",
        "siteName",
        "visitId",
        "isDeleted",
        "dateCreated",
        "dateModified",
        "lastUpdated",
        "recordData",
    }
)


@functools.lru_cache(maxsize=128)
def _get_model_field_aliases(
    model_cls: type[BaseModel],
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Extract and cache field alias mappings for a Pydantic model class."""
    model_field_to_serialized: dict[str, str] = {}
    all_field_aliases: dict[str, set[str]] = {}

    for fname, finfo in getattr(model_cls, "model_fields", {}).items():
        serialized_key = fname
        if (
            isinstance(getattr(finfo, "serialization_alias", None), str)
            and finfo.serialization_alias
        ):
            serialized_key = finfo.serialization_alias
        elif isinstance(getattr(finfo, "alias", None), str) and finfo.alias:
            serialized_key = finfo.alias

        field_aliases = {fname, serialized_key}
        if isinstance(getattr(finfo, "alias", None), str) and finfo.alias:
            field_aliases.add(finfo.alias)
        if (
            isinstance(getattr(finfo, "serialization_alias", None), str)
            and finfo.serialization_alias
        ):
            field_aliases.add(finfo.serialization_alias)
        if isinstance(getattr(finfo, "validation_alias", None), str) and finfo.validation_alias:
            field_aliases.add(finfo.validation_alias)

        for alias in field_aliases:
            model_field_to_serialized[alias] = serialized_key
            model_field_to_serialized.setdefault(alias.lower(), serialized_key)
            all_field_aliases.setdefault(alias, set()).update(field_aliases)
            all_field_aliases.setdefault(alias.lower(), set()).update(field_aliases)

    return model_field_to_serialized, all_field_aliases


@functools.lru_cache(maxsize=128)
def _get_model_consumed_keys(model_cls: type[BaseModel]) -> frozenset[str]:
    """Precompute base consumed keys for a Pydantic model class."""
    model_field_to_serialized, all_field_aliases = _get_model_field_aliases(model_cls)
    consumed = set(_BASE_SDTM_CONSUMED_KEYS)
    for initial_k in _BASE_SDTM_EXACT_CONSUMED_KEYS:
        if initial_k in model_field_to_serialized:
            serialized_k = model_field_to_serialized[initial_k]
            consumed.add(serialized_k)
            consumed.update(all_field_aliases.get(serialized_k, set()))
        if initial_k.lower() in model_field_to_serialized:
            serialized_k = model_field_to_serialized[initial_k.lower()]
            consumed.add(serialized_k)
            consumed.update(all_field_aliases.get(serialized_k, set()))
    return frozenset(consumed)


@functools.lru_cache(maxsize=512)
def _expand_model_var_consumed(
    model_cls: type[BaseModel],
    cand_names: tuple[str, ...],
) -> frozenset[str]:
    """Precompute serialized and alias keys consumed for a matched SDTM variable on *model_cls*."""
    model_field_to_serialized, all_field_aliases = _get_model_field_aliases(model_cls)
    extra: set[str] = set()
    for cand in cand_names:
        cand_lower = cand.lower()
        if cand in model_field_to_serialized:
            serialized_cand = model_field_to_serialized[cand]
            extra.add(serialized_cand)
            extra.update(all_field_aliases.get(serialized_cand, ()))
        if cand_lower in model_field_to_serialized:
            serialized_cand = model_field_to_serialized[cand_lower]
            extra.add(serialized_cand)
            extra.update(all_field_aliases.get(serialized_cand, ()))
        extra.update(all_field_aliases.get(cand, ()))
        extra.update(all_field_aliases.get(cand_lower, ()))
    return frozenset(extra)


@functools.lru_cache(maxsize=512)
def _get_model_var_serialized_set(
    model_cls: type[BaseModel],
    lower_cands: tuple[str, ...],
) -> frozenset[str]:
    """Precompute serialized field keys on *model_cls* matching a variable or its aliases."""
    model_field_to_serialized, _ = _get_model_field_aliases(model_cls)
    return frozenset(
        model_field_to_serialized[lc] for lc in lower_cands if lc in model_field_to_serialized
    )


def _mask_value_recursive(
    val: Any,
    *,
    registry: SensitivityRegistry,
    collapsed_phi_keys: frozenset[str],
) -> Any:
    """Recursively mask nested dict/list/tuple values against SensitivityRegistry and custom phi_keys."""
    if isinstance(val, dict):
        masked_dict: dict[str, Any] = {}
        for k, v in val.items():
            key_str = str(k)
            if (
                bool(collapsed_phi_keys)
                and not registry.is_exempt(key_str)
                and _collapse_alnum_key(key_str) in collapsed_phi_keys
            ) or registry.is_sensitive(key_str):
                masked_dict[k] = _MASKED_SENTINEL
            else:
                masked_dict[k] = _mask_value_recursive(
                    v,
                    registry=registry,
                    collapsed_phi_keys=collapsed_phi_keys,
                )
        return masked_dict
    if isinstance(val, list):
        return [
            _mask_value_recursive(
                item,
                registry=registry,
                collapsed_phi_keys=collapsed_phi_keys,
            )
            for item in val
        ]
    if isinstance(val, tuple):
        return tuple(
            _mask_value_recursive(
                item,
                registry=registry,
                collapsed_phi_keys=collapsed_phi_keys,
            )
            for item in val
        )
    return mask_clinical_phi(val, registry=registry)


def _record_id_sort_key(raw_id: Any) -> tuple[int, int, str]:
    """Build a deterministic comparable sort key for numeric, string, or missing record IDs."""
    if raw_id is None or raw_id == "":
        return (2, 0, "")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return (0, raw_id, "")
    if isinstance(raw_id, str):
        stripped = raw_id.strip()
        if not stripped:
            return (2, 0, "")
        try:
            return (0, int(stripped), stripped)
        except ValueError:
            return (1, 0, stripped)
    return (1, 0, str(raw_id))


def _dtc_sort_key(canonical_dtc: str | None) -> tuple[int, str, str]:
    """Place present canonical ISO 8601 timestamps before missing values using UTC instant order."""
    if not canonical_dtc:
        return (1, "", "")
    if len(canonical_dtc) > 10:
        try:
            dt = datetime.fromisoformat(canonical_dtc)
            if dt.tzinfo is not None:
                utc_iso = dt.astimezone(UTC).replace(tzinfo=None).isoformat()
                return (0, utc_iso, canonical_dtc)
            return (0, dt.isoformat(), canonical_dtc)
        except ValueError:
            pass
    return (0, canonical_dtc, canonical_dtc)


def _single_topic_sort_entry(v: Any) -> tuple[int, str]:
    """Build a comparable sort tuple for a single domain topic variable value."""
    if v is None or (isinstance(v, str) and not v):
        return (1, "")
    return (0, str(v))


def _topic_sort_key(topic_values: tuple[Any, ...]) -> tuple[tuple[int, str], ...]:
    """Build comparable sort tuples for domain topic variable values."""
    return tuple(map(_single_topic_sort_entry, topic_values))


def _extract_stream_usubjid_and_id(rec: Any) -> tuple[str, tuple[int, int, str]]:
    """Extract (usubjid, record_id_sort_key) from a raw Record, model, or dict for stream merging."""
    rec_data = getattr(rec, "record_data", None)
    usubjid: Any = None
    raw_id: Any = getattr(rec, "record_id", None)
    if raw_id is None:
        raw_id = getattr(rec, "recordId", None)

    if isinstance(rec_data, dict):
        usubjid = rec_data.get("USUBJID") or rec_data.get("usubjid")
    if isinstance(rec, dict):
        rd = rec.get("record_data") or rec.get("recordData")
        if isinstance(rd, dict) and not usubjid:
            usubjid = rd.get("USUBJID") or rd.get("usubjid")
        if not usubjid:
            usubjid = rec.get("USUBJID") or rec.get("subjectKey") or rec.get("subject_key")
        if raw_id is None:
            raw_id = rec.get("recordId") if "recordId" in rec else rec.get("record_id")
    if not usubjid:
        usubjid = getattr(rec, "subject_key", None) or getattr(rec, "subjectKey", None) or ""
    if raw_id is None:
        raw_id = getattr(rec, "record_oid", None) or (
            rec.get("recordOid") if isinstance(rec, dict) else None
        )
    return str(usubjid), _record_id_sort_key(raw_id)


def _canonical_record_id_key(raw_id: Any) -> str | None:
    """Normalize a record identifier to a canonical string key for sidecar lineage."""
    if raw_id is None or isinstance(raw_id, bool):
        return None
    text = str(raw_id).strip()
    return text if text else None


def _normalize_positive_visitnum(val: Any) -> int | None:
    """Coerce positive integer visit identifiers to ``int``; normalize ``<= 0`` or invalid to ``None``."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, float):
        if val.is_integer():
            ival = int(val)
            return ival if ival > 0 else None
        return None
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        try:
            ival = int(stripped)
            return ival if ival > 0 else None
        except ValueError:
            return None
    return None


@dataclass
class _PreparedSdtmRow:
    """Normalized SDTM row prior to final per-subject sequence number assignment."""

    usubjid: str | None
    sort_key: tuple[tuple[int, str, str], tuple[tuple[int, str], ...], tuple[int, int, str], int]
    row: dict[str, Any]
    record_id: Any = None
    record_id_key: str | None = None


@dataclass
class _FormLabelContext:
    """Cached per-form variable label lookup and derived sensitive mapping targets."""

    form_exact: Mapping[str, str] | None
    form_lower: Mapping[str, str] | None
    sensitive_mapped_targets: frozenset[str]
    key_label_sensitive: dict[str, bool]


def _extract_meta_attr(item: Any, *names: str) -> Any:
    """Return the first non-None attribute or mapping entry matching *names*."""
    if isinstance(item, Mapping):
        for name in names:
            if name in item and item[name] is not None:
                return item[name]
        return None
    for name in names:
        val = getattr(item, name, None)
        if val is not None:
            return val
    return None


def _freeze_label_pair(
    exact_map: dict[str, str],
    lower_map: dict[str, str],
) -> tuple[Mapping[str, str], Mapping[str, str]]:
    """Return immutable read-only views for an exact/lowercase label dictionary pair."""
    return (MappingProxyType(exact_map), MappingProxyType(lower_map))


@dataclass(frozen=True, slots=True)
class VariableLabelIndex:
    """Immutable index of EDC variable labels scoped by ``form_key``, ``form_id``, and study."""

    global_labels: Mapping[str, str]
    global_labels_lower: Mapping[str, str]
    by_form_key: Mapping[str, tuple[Mapping[str, str], Mapping[str, str]]]
    by_form_key_collapsed: Mapping[str, tuple[Mapping[str, str], Mapping[str, str]]]
    by_form_id: Mapping[int, tuple[Mapping[str, str], Mapping[str, str]]]
    form_key_by_id: Mapping[int, str]

    def __bool__(self) -> bool:
        """Return True when the index contains at least one variable label mapping."""
        return bool(self.global_labels or self.by_form_key or self.by_form_id)

    @classmethod
    def empty(cls) -> VariableLabelIndex:
        """Return an empty immutable :class:`VariableLabelIndex`."""
        empty_str_map: Mapping[str, str] = MappingProxyType({})
        return cls(
            global_labels=empty_str_map,
            global_labels_lower=empty_str_map,
            by_form_key=MappingProxyType({}),
            by_form_key_collapsed=MappingProxyType({}),
            by_form_id=MappingProxyType({}),
            form_key_by_id=MappingProxyType({}),
        )

    @classmethod
    def from_mappings(
        cls,
        *,
        variable_labels: Mapping[str, str] | None = None,
        variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    ) -> VariableLabelIndex:
        """Construct a :class:`VariableLabelIndex` from explicit global and per-form mappings."""
        return cls.from_metadata(
            variable_labels=variable_labels,
            variable_labels_by_form=variable_labels_by_form,
        )

    @classmethod
    def from_metadata(
        cls,
        variables: Iterable[Any] = (),
        forms: Iterable[Any] = (),
        *,
        variable_labels: Mapping[str, str] | None = None,
        variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    ) -> VariableLabelIndex:
        """Construct an immutable :class:`VariableLabelIndex` from study variables and forms."""
        global_exact: dict[str, str] = {}
        global_lower: dict[str, str] = {}
        form_key_by_id: dict[int, str] = {}
        by_fk_mut: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        by_fid_mut: dict[int, tuple[dict[str, str], dict[str, str]]] = {}

        for form in forms:
            raw_fk = _extract_meta_attr(form, "form_key", "formKey")
            raw_fid = _extract_meta_attr(form, "form_id", "formId")
            fk_clean = str(raw_fk).strip() if raw_fk else ""
            fid_int = _coerce_form_id_int(raw_fid)
            if fk_clean and fid_int is not None:
                form_key_by_id[fid_int] = fk_clean

        def _add_global(var_name: str, label: str, *, overwrite: bool) -> None:
            if overwrite:
                global_exact[var_name] = label
                global_lower[var_name.lower()] = label
            else:
                global_exact.setdefault(var_name, label)
                global_lower.setdefault(var_name.lower(), label)

        def _add_form_key(fk_clean: str, var_name: str, label: str) -> None:
            exact_m, lower_m = by_fk_mut.setdefault(fk_clean, ({}, {}))
            exact_m[var_name] = label
            lower_m.setdefault(var_name.lower(), label)

        def _add_form_id(fid_int: int, var_name: str, label: str) -> None:
            exact_m, lower_m = by_fid_mut.setdefault(fid_int, ({}, {}))
            exact_m[var_name] = label
            lower_m.setdefault(var_name.lower(), label)

        for var in variables:
            raw_vn = _extract_meta_attr(var, "variable_name", "variableName", "name")
            if not raw_vn:
                continue
            vn_clean = str(raw_vn).strip()
            if not vn_clean:
                continue
            raw_lbl = _extract_meta_attr(var, "label", "description")
            lbl_clean = str(raw_lbl).strip() if raw_lbl is not None else ""
            if not lbl_clean:
                continue
            _add_global(vn_clean, lbl_clean, overwrite=False)
            raw_fid = _extract_meta_attr(var, "form_id", "formId")
            fid_int = _coerce_form_id_int(raw_fid)
            raw_fk = _extract_meta_attr(var, "form_key", "formKey")
            fk_clean = str(raw_fk).strip() if raw_fk else ""
            if not fk_clean and fid_int is not None:
                fk_clean = form_key_by_id.get(fid_int, "")
            if fid_int is not None:
                _add_form_id(fid_int, vn_clean, lbl_clean)
            if fk_clean:
                _add_form_key(fk_clean, vn_clean, lbl_clean)

        if variable_labels:
            for raw_k, raw_lbl in variable_labels.items():
                k_clean = str(raw_k).strip()
                lbl_clean = str(raw_lbl).strip() if raw_lbl is not None else ""
                if k_clean and lbl_clean:
                    _add_global(k_clean, lbl_clean, overwrite=True)

        if variable_labels_by_form:
            for raw_form_ref, raw_map in variable_labels_by_form.items():
                if not raw_map:
                    continue
                is_int_ref = isinstance(raw_form_ref, int) and not isinstance(raw_form_ref, bool)
                fid_ref = raw_form_ref if is_int_ref and raw_form_ref > 0 else None
                fk_ref = "" if is_int_ref else str(raw_form_ref).strip()
                if not fk_ref and fid_ref is not None:
                    fk_ref = form_key_by_id.get(fid_ref, "")
                if fid_ref is None and not fk_ref:
                    continue
                for raw_k, raw_lbl in raw_map.items():
                    k_clean = str(raw_k).strip()
                    lbl_clean = str(raw_lbl).strip() if raw_lbl is not None else ""
                    if not (k_clean and lbl_clean):
                        continue
                    if fid_ref is not None:
                        _add_form_id(fid_ref, k_clean, lbl_clean)
                    if fk_ref:
                        _add_form_key(fk_ref, k_clean, lbl_clean)

        frozen_fk: dict[str, tuple[Mapping[str, str], Mapping[str, str]]] = {}
        frozen_fk_collapsed: dict[str, tuple[Mapping[str, str], Mapping[str, str]]] = {}
        for fk_clean, (exact_m, lower_m) in by_fk_mut.items():
            pair = _freeze_label_pair(exact_m, lower_m)
            frozen_fk[fk_clean] = pair
            fk_collapsed = _collapse_alnum_key(fk_clean)
            if fk_collapsed:
                frozen_fk_collapsed.setdefault(fk_collapsed, pair)

        frozen_fid: dict[int, tuple[Mapping[str, str], Mapping[str, str]]] = {
            fid_int: _freeze_label_pair(exact_m, lower_m)
            for fid_int, (exact_m, lower_m) in by_fid_mut.items()
        }

        return cls(
            global_labels=MappingProxyType(global_exact),
            global_labels_lower=MappingProxyType(global_lower),
            by_form_key=MappingProxyType(frozen_fk),
            by_form_key_collapsed=MappingProxyType(frozen_fk_collapsed),
            by_form_id=MappingProxyType(frozen_fid),
            form_key_by_id=MappingProxyType(form_key_by_id),
        )

    def resolve_form_key(
        self,
        *,
        form_id: int | None = None,
        form_key: str | None = None,
    ) -> str | None:
        """Resolve a canonical ``form_key`` from explicit ``form_key`` or indexed ``form_id``."""
        if form_key:
            fk_clean = form_key.strip()
            if fk_clean:
                return fk_clean
        if form_id is not None:
            return self.form_key_by_id.get(form_id)
        return None

    def resolve_form_maps(
        self,
        *,
        form_id: int | None = None,
        form_key: str | None = None,
    ) -> tuple[Mapping[str, str] | None, Mapping[str, str] | None]:
        """Return ``(exact_map, lower_map)`` for ``form_key`` or ``form_id`` if indexed."""
        pair: tuple[Mapping[str, str], Mapping[str, str]] | None = None
        if form_key:
            fk_clean = form_key.strip()
            if fk_clean:
                pair = self.by_form_key.get(fk_clean)
                if pair is None:
                    fk_collapsed = _collapse_alnum_key(fk_clean)
                    if fk_collapsed:
                        pair = self.by_form_key_collapsed.get(fk_collapsed)
        if pair is None and form_id is not None:
            pair = self.by_form_id.get(form_id)
            if pair is None:
                mapped_fk = self.form_key_by_id.get(form_id)
                if mapped_fk:
                    pair = self.by_form_key.get(mapped_fk)
                    if pair is None:
                        fk_collapsed = _collapse_alnum_key(mapped_fk)
                        if fk_collapsed:
                            pair = self.by_form_key_collapsed.get(fk_collapsed)
        if pair is None:
            return None, None
        return pair[0], pair[1]

    def resolve_label(
        self,
        key: str,
        *,
        form_id: int | None = None,
        form_key: str | None = None,
    ) -> str | None:
        """Resolve *key*'s label from form-scoped metadata first, falling back to study-wide."""
        form_exact, form_lower = self.resolve_form_maps(form_id=form_id, form_key=form_key)
        if form_exact is not None:
            lbl = form_exact.get(key)
            if lbl is not None:
                return lbl
            if form_lower is not None:
                lbl_l = form_lower.get(key.lower())
                if lbl_l is not None:
                    return lbl_l
        if self.global_labels:
            lbl = self.global_labels.get(key)
            if lbl is not None:
                return lbl
            return self.global_labels_lower.get(key.lower())
        return None

    def is_key_sensitive(
        self,
        key: str,
        *,
        form_id: int | None = None,
        form_key: str | None = None,
        phi_keys: Iterable[str] | None = None,
        collapsed_phi_keys: frozenset[str] | set[str] | None = None,
        registry: SensitivityRegistry | None = None,
    ) -> bool:
        """Return True when *key* or its resolved label indicates PHI."""
        return is_variable_key_sensitive(
            key,
            variable_label_index=self,
            form_id=form_id,
            form_key=form_key,
            phi_keys=phi_keys,
            collapsed_phi_keys=collapsed_phi_keys,
            registry=registry,
        )

    def with_updates(
        self,
        *,
        variables: Iterable[Any] = (),
        forms: Iterable[Any] = (),
        variable_labels: Mapping[str, str] | None = None,
        variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    ) -> VariableLabelIndex:
        """Return a new :class:`VariableLabelIndex` merging existing entries with updates."""
        merged_global: dict[str, str] = dict(self.global_labels)
        merged_by_form: dict[Any, dict[str, str]] = {
            fk: dict(pair[0]) for fk, pair in self.by_form_key.items()
        }
        for fid, pair in self.by_form_id.items():
            merged_by_form[fid] = dict(pair[0])

        delta = VariableLabelIndex.from_metadata(
            variables=variables,
            forms=forms,
            variable_labels=variable_labels,
            variable_labels_by_form=variable_labels_by_form,
        )
        merged_global.update(delta.global_labels)
        for fk, pair in delta.by_form_key.items():
            merged_by_form.setdefault(fk, {}).update(pair[0])
        for fid, pair in delta.by_form_id.items():
            merged_by_form.setdefault(fid, {}).update(pair[0])

        merged_forms: list[dict[str, Any]] = [
            {"formId": fid, "formKey": fk}
            for fid, fk in {**self.form_key_by_id, **delta.form_key_by_id}.items()
        ]
        return VariableLabelIndex.from_metadata(
            forms=merged_forms,
            variable_labels=merged_global,
            variable_labels_by_form=merged_by_form,
        )


def is_variable_key_sensitive(
    key: str,
    *,
    label: str | None = None,
    variable_label_index: VariableLabelIndex | None = None,
    form_id: int | None = None,
    form_key: str | None = None,
    phi_keys: Iterable[str] | None = None,
    collapsed_phi_keys: frozenset[str] | set[str] | None = None,
    registry: SensitivityRegistry | None = None,
) -> bool:
    """Return True when a variable *key* or its resolved label indicates PHI.

    Evaluates ``registry`` (defaulting to ``global_sensitivity_registry``)
    exemptions first, then raw variable key sensitivity (registry and custom
    ``phi_keys`` / ``collapsed_phi_keys``), and finally form-scoped or
    study-wide variable label sensitivity.
    """
    if not key:
        return False
    active_registry = global_sensitivity_registry if registry is None else registry
    if active_registry.is_exempt(key):
        return False

    resolved_collapsed: frozenset[str] | set[str]
    if collapsed_phi_keys is not None:
        resolved_collapsed = collapsed_phi_keys
    elif phi_keys:
        resolved_collapsed = frozenset(_collapse_alnum_key(pk) for pk in phi_keys if pk)
    else:
        resolved_collapsed = frozenset()

    if active_registry.is_sensitive(key):
        return True
    if resolved_collapsed and _collapse_alnum_key(key) in resolved_collapsed:
        return True

    resolved_label: str | None = label
    if resolved_label is None and variable_label_index is not None:
        resolved_label = variable_label_index.resolve_label(
            key,
            form_id=form_id,
            form_key=form_key,
        )
    if not resolved_label:
        return False
    stripped_label = resolved_label.strip()
    if not stripped_label or active_registry.is_exempt(stripped_label):
        return False
    if active_registry.is_sensitive(stripped_label):
        return True
    return bool(resolved_collapsed and _collapse_alnum_key(stripped_label) in resolved_collapsed)


def _resolve_variable_label_index(
    variable_label_index: VariableLabelIndex | None,
    variable_labels: Mapping[str, str] | None,
    variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None,
) -> VariableLabelIndex | None:
    """Resolve an optional :class:`VariableLabelIndex` from index and/or legacy label dicts."""
    if variable_label_index is not None:
        if variable_labels or variable_labels_by_form:
            return variable_label_index.with_updates(
                variable_labels=variable_labels,
                variable_labels_by_form=variable_labels_by_form,
            )
        return variable_label_index if variable_label_index else None
    if variable_labels or variable_labels_by_form:
        built = VariableLabelIndex.from_mappings(
            variable_labels=variable_labels,
            variable_labels_by_form=variable_labels_by_form,
        )
        return built if built else None
    return None


class _SdtmNormalizer:
    """Reusable per-domain normalizer encapsulating SDTM specs, enrichment, and PHI redaction."""

    def __init__(
        self,
        *,
        domain: str,
        study_key: str,
        include_deleted: bool,
        mask_phi: bool,
        pipeline: Any | None = None,
        phi_keys: Iterable[str] | None = None,
        registry: SensitivityRegistry | None = None,
        preserve_record_id: bool = False,
        variable_labels: Mapping[str, str] | None = None,
        variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
        variable_label_index: VariableLabelIndex | None = None,
        _spec_override: Mapping[str, Any] | None = None,
    ) -> None:
        domain_clean = resolve_sdtm_domain(domain)
        self.domain_clean = domain_clean
        self.study_key = study_key
        self.include_deleted = include_deleted
        self.mask_phi = mask_phi
        self.preserve_record_id = bool(preserve_record_id)
        self.pipeline = pipeline
        self.registry: SensitivityRegistry = (
            global_sensitivity_registry if registry is None else registry
        )
        self.include_seq = domain_clean != "DM"
        self.seq_var = f"{domain_clean}SEQ"

        spec: Mapping[str, Any] | None = (
            _spec_override if _spec_override is not None else SDTM_DOMAIN_SPECS.get(domain_clean)
        )
        if spec:
            self.std_vars: list[str] = list(spec["variables"])
            self.alias_map: dict[str, list[str]] = spec["aliases"]
            self.flag_vars: set[str] = spec["flags"]
            self.dtc_vars: set[str] = spec["dtc"]
            self.primary_dtc: str = spec["primary_dtc"]
            self.topic_vars: tuple[str, ...] = spec["topic_vars"]
        else:
            self.std_vars = (
                ["STUDYID", "DOMAIN", "USUBJID", self.seq_var]
                if self.include_seq
                else ["STUDYID", "DOMAIN", "USUBJID"]
            )
            self.alias_map = {}
            self.flag_vars = set()
            self.dtc_vars = set()
            self.primary_dtc = f"{domain_clean}STDTC"
            self.topic_vars = (
                f"{domain_clean}TERM",
                f"{domain_clean}TRT",
                f"{domain_clean}TESTCD",
                f"{domain_clean}TEST",
                "SUBJID",
            )

        self.has_enrichment_transforms = bool(
            pipeline is not None
            and (
                getattr(pipeline, "terminology", None)
                or getattr(pipeline, "all_mappings", None)
                or getattr(pipeline, "mappings", None)
            )
        )
        self.terminology: dict[str, dict[str, str]] = (
            getattr(pipeline, "terminology", {}) if pipeline is not None else {}
        )
        merged_phi_keys: set[str] = set()
        if pipeline is not None and getattr(pipeline, "phi_keys", None):
            merged_phi_keys.update(k for k in pipeline.phi_keys if k)
        if phi_keys is not None:
            merged_phi_keys.update(k for k in phi_keys if k)
        self.pipeline_phi_keys: set[str] = merged_phi_keys
        self.collapsed_phi_keys: frozenset[str] = frozenset(
            _collapse_alnum_key(pk) for pk in self.pipeline_phi_keys
        )
        self._exempt_cache: dict[str, bool] = {}
        self._sens_cache: dict[str, bool] = {}
        self.sensitive_mapped_targets: frozenset[str] = frozenset()
        sensitive_targets: set[str] = set()
        domain_label_rules: list[tuple[str | None, str, str]] = []
        remaps_usubjid = False
        all_rules = getattr(pipeline, "all_mappings", None) if pipeline is not None else None
        if all_rules is None and pipeline is not None:
            mappings_dict = getattr(pipeline, "mappings", None)
            if isinstance(mappings_dict, Mapping):
                all_rules = list(mappings_dict.values())
        if all_rules:
            for rule in all_rules:
                rule_dom = resolve_sdtm_domain(getattr(rule, "domain", None), fallback="")
                if rule_dom and rule_dom != domain_clean:
                    continue
                src_var = getattr(rule, "source_variable_name", "") or ""
                is_usubjid_target = bool(
                    rule.target_field and rule.target_field.strip().upper() == "USUBJID"
                )
                if is_usubjid_target:
                    remaps_usubjid = True
                if (
                    rule.target_field
                    and src_var
                    and (is_usubjid_target or not self._is_exempt_key(rule.target_field))
                ):
                    target_collapsed = _collapse_alnum_key(rule.target_field)
                    if self._is_sensitive_key(src_var):
                        sensitive_targets.add(target_collapsed)
                    raw_rule_fk = getattr(rule, "source_form_key", None)
                    rule_fk_collapsed = (
                        _collapse_alnum_key(str(raw_rule_fk)) if raw_rule_fk else None
                    )
                    domain_label_rules.append(
                        (rule_fk_collapsed or None, src_var, target_collapsed)
                    )
        self.sensitive_mapped_targets = frozenset(sensitive_targets)
        self._domain_label_rules: tuple[tuple[str | None, str, str], ...] = tuple(
            domain_label_rules
        )
        self._variable_label_index: VariableLabelIndex | None = _resolve_variable_label_index(
            variable_label_index,
            variable_labels,
            variable_labels_by_form,
        )
        self._has_variable_labels: bool = bool(self.mask_phi and self._variable_label_index)
        self._form_label_ctx_cache: dict[tuple[int | None, str | None], _FormLabelContext] = {}
        self._sens_cache.clear()
        self.remaps_usubjid = remaps_usubjid
        self._usubjid_is_sensitive = self._is_sensitive_key("USUBJID")
        self._subject_key_is_sensitive = self._is_sensitive_key(
            "subject_key"
        ) or self._is_sensitive_key("subjectKey")
        self._topic_set = frozenset(self.topic_vars)
        self._compiled_std_vars: tuple[
            tuple[
                str,
                str,
                str,
                tuple[tuple[str, str], ...],
                tuple[str, ...],
                frozenset[str],
                tuple[str, ...],
                bool,
                bool,
                bool,
                bool,
                bool,
                bool,
            ],
            ...,
        ] = tuple(
            (
                vname,
                vname.lower(),
                _collapse_alnum_key(vname),
                tuple((c, c.lower()) for c in self.alias_map.get(vname, [])),
                tuple(self.alias_map.get(vname, [])),
                frozenset((vname.lower(), *(c.lower() for c in self.alias_map.get(vname, [])))),
                (vname.lower(), *(c.lower() for c in self.alias_map.get(vname, []))),
                vname in self.dtc_vars or vname.endswith("DTC"),
                _is_birth_dtc_key(vname),
                vname in self.flag_vars or vname.endswith("SET"),
                self._is_exempt_key(vname),
                self._is_sensitive_key(vname),
                vname in self._topic_set,
            )
            for vname in self.std_vars
            if vname not in ("STUDYID", "DOMAIN", "USUBJID", self.seq_var)
        )
        self._compiled_ordering_std_vars = tuple(
            entry for entry in self._compiled_std_vars if entry[7] or entry[12]
        )
        non_ordering_lower: set[str] = set()
        for entry in self._compiled_std_vars:
            if not (entry[7] or entry[12]):
                non_ordering_lower.update(entry[5])
        self._non_ordering_std_all_lower: frozenset[str] = frozenset(non_ordering_lower)
        ordering_std_names = {entry[0] for entry in self._compiled_ordering_std_vars}
        self._primary_dtc_in_std: bool = self.primary_dtc in ordering_std_names
        self._all_topics_in_std: bool = self._topic_set.issubset(ordering_std_names)
        self._has_usubjid_label_rules: bool = any(
            target == "usubjid" for _, _, target in self._domain_label_rules
        )

        ordering_collapsed_keys: set[str] = {
            "usubjid",
            "subjectkey",
            _collapse_alnum_key(self.primary_dtc),
        }
        for dtc_var in self.dtc_vars:
            ordering_collapsed_keys.add(_collapse_alnum_key(dtc_var))
        for topic_var in self.topic_vars:
            ordering_collapsed_keys.add(_collapse_alnum_key(topic_var))
        for entry in self._compiled_ordering_std_vars:
            ordering_collapsed_keys.add(entry[2])
            for cand_name in entry[4]:
                ordering_collapsed_keys.add(_collapse_alnum_key(cand_name))

        def _affects_ordering_field(field_name: str) -> bool:
            stripped = field_name.strip()
            if not stripped:
                return False
            if _collapse_alnum_key(stripped) in ordering_collapsed_keys:
                return True
            upper_name = stripped.upper()
            return upper_name.endswith("DTC") or _is_birth_dtc_key(stripped)

        ordering_needs_terminology = False
        if self.terminology:
            for term_key in self.terminology:
                if not isinstance(term_key, str) or not term_key.strip():
                    continue
                if "." in term_key:
                    dom_prefix, var_part = term_key.split(".", 1)
                    resolved_dom = resolve_sdtm_domain(dom_prefix, fallback="")
                    if resolved_dom and resolved_dom != domain_clean:
                        continue
                    candidate_field = var_part
                else:
                    candidate_field = term_key
                if _affects_ordering_field(candidate_field):
                    ordering_needs_terminology = True
                    break
        self._ordering_needs_terminology: bool = ordering_needs_terminology

        ordering_needs_pipeline = False
        if pipeline is not None:
            if not hasattr(pipeline, "terminology") or ordering_needs_terminology:
                ordering_needs_pipeline = True
            elif all_rules:
                for rule in all_rules:
                    rule_dom = resolve_sdtm_domain(getattr(rule, "domain", None), fallback="")
                    if rule_dom and rule_dom != domain_clean:
                        continue
                    src_var = getattr(rule, "source_variable_name", "") or ""
                    tgt_var = getattr(rule, "target_field", "") or ""
                    if (tgt_var and _affects_ordering_field(tgt_var)) or (
                        src_var and _affects_ordering_field(src_var)
                    ):
                        ordering_needs_pipeline = True
                        break
        self._ordering_needs_pipeline: bool = ordering_needs_pipeline

    def _is_exempt_key(self, key: str) -> bool:
        """Cached exemption lookup for *key*."""
        res = self._exempt_cache.get(key)
        if res is None:
            res = self.registry.is_exempt(key)
            self._exempt_cache[key] = res
        return res

    def _is_sensitive_key(self, key: str) -> bool:
        """Return True when *key* is sensitive via active registry, study config, or mapping."""
        res = self._sens_cache.get(key)
        if res is not None:
            return res
        if self._is_exempt_key(key):
            self._sens_cache[key] = False
            return False
        if self.registry.is_sensitive(key):
            self._sens_cache[key] = True
            return True
        if self.collapsed_phi_keys or self.sensitive_mapped_targets:
            collapsed = _collapse_alnum_key(key)
            matched = (
                collapsed in self.collapsed_phi_keys or collapsed in self.sensitive_mapped_targets
            )
            self._sens_cache[key] = matched
            return matched
        self._sens_cache[key] = False
        return False

    def _is_label_sensitive(self, label: str | None) -> bool:
        """Return True when human-readable *label* indicates PHI via registry or custom phi_keys."""
        if not label:
            return False
        stripped = label.strip()
        if not stripped:
            return False
        if self.registry.is_sensitive(stripped):
            return True
        if self.collapsed_phi_keys and not self._is_exempt_key(stripped):
            return _collapse_alnum_key(stripped) in self.collapsed_phi_keys
        return False

    def _resolve_label_for_ctx(self, key: str, ctx: _FormLabelContext) -> str | None:
        """Resolve *key*'s label from form-scoped metadata first, falling back to global labels."""
        if ctx.form_exact is not None:
            lbl = ctx.form_exact.get(key)
            if lbl is not None:
                return lbl
            if ctx.form_lower is not None:
                lbl_l = ctx.form_lower.get(key.lower())
                if lbl_l is not None:
                    return lbl_l
        if self._variable_label_index is not None and self._variable_label_index.global_labels:
            lbl = self._variable_label_index.global_labels.get(key)
            if lbl is not None:
                return lbl
            return self._variable_label_index.global_labels_lower.get(key.lower())
        return None

    def _is_key_label_sensitive(self, key: str, ctx: _FormLabelContext) -> bool:
        """Return True when *key* is not exempt and its resolved label is PHI-sensitive."""
        cached = ctx.key_label_sensitive.get(key)
        if cached is not None:
            return cached
        if self._is_exempt_key(key):
            ctx.key_label_sensitive[key] = False
            return False
        res = self._is_label_sensitive(self._resolve_label_for_ctx(key, ctx))
        ctx.key_label_sensitive[key] = res
        return res

    def _get_form_label_context(
        self,
        form_key: str | None = None,
        form_id: int | None = None,
    ) -> _FormLabelContext:
        """Build and cache per-form label lookup and inherited sensitive mapping targets."""
        cache_key = (form_id, form_key)
        cached = self._form_label_ctx_cache.get(cache_key)
        if cached is not None:
            return cached
        form_exact: Mapping[str, str] | None = None
        form_lower: Mapping[str, str] | None = None
        effective_form_key = form_key
        if self._variable_label_index is not None:
            form_exact, form_lower = self._variable_label_index.resolve_form_maps(
                form_id=form_id,
                form_key=form_key,
            )
            effective_form_key = self._variable_label_index.resolve_form_key(
                form_id=form_id,
                form_key=form_key,
            )
        fk_collapsed = _collapse_alnum_key(effective_form_key) if effective_form_key else ""
        temp_ctx = _FormLabelContext(
            form_exact=form_exact,
            form_lower=form_lower,
            sensitive_mapped_targets=frozenset(),
            key_label_sensitive={},
        )
        sens_targets: set[str] = set()
        if self._domain_label_rules:
            for rule_fk_collapsed, src_var, target_collapsed in self._domain_label_rules:
                if rule_fk_collapsed and (not fk_collapsed or rule_fk_collapsed != fk_collapsed):
                    continue
                if self._is_key_label_sensitive(src_var, temp_ctx):
                    sens_targets.add(target_collapsed)
        ctx = _FormLabelContext(
            form_exact=form_exact,
            form_lower=form_lower,
            sensitive_mapped_targets=frozenset(sens_targets),
            key_label_sensitive=temp_ctx.key_label_sensitive,
        )
        self._form_label_ctx_cache[cache_key] = ctx
        return ctx

    def _apply_var_terminology(self, var_name: str, val: Any) -> Any:
        """Apply domain-qualified or variable-keyed StudyConfiguration terminology lookups."""
        if not self.terminology or val is None or isinstance(val, (dict, list, tuple)):
            return val
        str_val = str(val)
        domain_qual = f"{self.domain_clean}.{var_name}"
        if domain_qual in self.terminology and str_val in self.terminology[domain_qual]:
            return self.terminology[domain_qual][str_val]
        if var_name in self.terminology and str_val in self.terminology[var_name]:
            return self.terminology[var_name][str_val]
        return val

    def _unpack_record_payload(
        self,
        rec: Any,
    ) -> tuple[
        dict[str, Any],
        type[BaseModel] | None,
        dict[str, str],
        dict[str, set[str]],
        frozenset[str] | set[str],
        Any,
        Any,
        Any,
    ]:
        """Extract record dictionary, model metadata, and envelope identifiers."""
        model_cls: type[BaseModel] | None = None
        model_field_to_serialized: dict[str, str] = {}
        all_field_aliases: dict[str, set[str]] = {}
        base_consumed: frozenset[str] | set[str] = _BASE_SDTM_CONSUMED_KEYS
        raw_record_id: Any = None
        raw_visit_id: Any = None
        subj_fallback: Any = None

        if isinstance(rec, BaseModel):
            rec_ns = rec.__dict__
            raw_record_id = rec_ns.get("record_id")
            if raw_record_id is None:
                raw_record_id = rec_ns.get("recordId")
            raw_visit_id = rec_ns.get("visit_id")
            if raw_visit_id is None:
                raw_visit_id = rec_ns.get("visitId")
            subj_fallback = rec_ns.get("subject_key") or rec_ns.get("subjectKey")
            direct_rd = rec_ns.get("record_data")
            if direct_rd is not None:
                rec_dict = dict(direct_rd) if isinstance(direct_rd, Mapping) else {}
                if subj_fallback:
                    rec_dict.setdefault("subject_key", subj_fallback)
                    rec_dict.setdefault("subjectKey", subj_fallback)
            else:
                rec_dict = rec.model_dump(by_alias=True)
                model_cls = type(rec)
                model_field_to_serialized, all_field_aliases = _get_model_field_aliases(model_cls)
                base_consumed = _get_model_consumed_keys(model_cls)
        elif isinstance(rec, Mapping):
            rec_dict = dict(rec)
        else:
            raw_record_id = getattr(rec, "record_id", None)
            if raw_record_id is None:
                raw_record_id = getattr(rec, "recordId", None)
            raw_visit_id = getattr(rec, "visit_id", None)
            if raw_visit_id is None:
                raw_visit_id = getattr(rec, "visitId", None)
            subj_fallback = getattr(rec, "subject_key", None) or getattr(rec, "subjectKey", None)
            direct_rd = getattr(rec, "record_data", None)
            if direct_rd is None:
                direct_rd = getattr(rec, "recordData", None)
            if isinstance(direct_rd, Mapping):
                rec_dict = dict(direct_rd)
                if subj_fallback:
                    rec_dict.setdefault("subject_key", subj_fallback)
                    rec_dict.setdefault("subjectKey", subj_fallback)
            else:
                rec_dict = dict(getattr(rec, "__dict__", {}))

        for nested_key in ("record_data", "recordData"):
            if nested_key in rec_dict and isinstance(rec_dict[nested_key], Mapping):
                nested_data = dict(rec_dict.pop(nested_key))
                for k, v in nested_data.items():
                    if k not in rec_dict:
                        rec_dict[k] = v

        if raw_record_id is None:
            raw_record_id = self._resolve_fallback_record_id(rec, rec_dict)

        if raw_visit_id is None:
            for vk in ("VISITNUM", "visitnum", "visitId", "visit_id"):
                if vk in rec_dict and rec_dict[vk] is not None:
                    raw_visit_id = rec_dict[vk]
                    break

        return (
            rec_dict,
            model_cls,
            model_field_to_serialized,
            all_field_aliases,
            base_consumed,
            raw_record_id,
            raw_visit_id,
            subj_fallback,
        )

    @staticmethod
    def _resolve_fallback_record_id(rec: Any, rec_dict: Mapping[str, Any]) -> Any:
        """Resolve record identifier from unpacked dictionary or object attributes."""
        for key in ("recordId", "record_id", "RECORD_ID"):
            if key in rec_dict:
                return rec_dict.get(key)
        if isinstance(rec, BaseModel):
            return (
                rec.__dict__.get("record_oid")
                or rec.__dict__.get("recordOid")
                or rec_dict.get("recordOid")
                or rec_dict.get("record_oid")
            )
        if isinstance(rec, Mapping):
            return rec_dict.get("recordOid") or rec_dict.get("record_oid")
        return (
            getattr(rec, "record_oid", None)
            or getattr(rec, "recordOid", None)
            or rec_dict.get("recordOid")
            or rec_dict.get("record_oid")
        )

    @staticmethod
    def _resolve_candidate_value(
        var_name: str,
        var_lower: str,
        cand_pairs: tuple[tuple[str, str], ...],
        rec_dict: dict[str, Any],
        lower_rec_dict: dict[str, tuple[str, Any]],
        model_field_to_serialized: dict[str, str],
    ) -> tuple[str | None, Any]:
        """Match an SDTM variable or one of its aliases in *rec_dict*."""
        if var_name in rec_dict:
            return var_name, rec_dict[var_name]
        if var_lower in lower_rec_dict:
            return lower_rec_dict[var_lower]
        if (
            var_name in model_field_to_serialized
            and model_field_to_serialized[var_name] in rec_dict
        ):
            fk = model_field_to_serialized[var_name]
            return fk, rec_dict[fk]
        if (
            var_lower in model_field_to_serialized
            and model_field_to_serialized[var_lower] in rec_dict
        ):
            fk = model_field_to_serialized[var_lower]
            return fk, rec_dict[fk]
        for cand, cand_lower in cand_pairs:
            if cand in rec_dict:
                return cand, rec_dict[cand]
            if cand_lower in lower_rec_dict:
                return lower_rec_dict[cand_lower]
            if cand in model_field_to_serialized and model_field_to_serialized[cand] in rec_dict:
                fk = model_field_to_serialized[cand]
                return fk, rec_dict[fk]
            if (
                cand_lower in model_field_to_serialized
                and model_field_to_serialized[cand_lower] in rec_dict
            ):
                fk = model_field_to_serialized[cand_lower]
                return fk, rec_dict[fk]
        return None, None

    def _populate_std_vars(
        self,
        row: dict[str, Any],
        rec_dict: dict[str, Any],
        lower_rec_dict: dict[str, tuple[str, Any]],
        consumed_keys: set[str],
        unmasked_topic_map: dict[str, Any],
        model_cls: type[BaseModel] | None,
        model_field_to_serialized: dict[str, str],
        all_field_aliases: dict[str, set[str]],
        form_label_ctx: _FormLabelContext | None = None,
    ) -> str | None:
        """Populate domain-standard SDTM variables on *row* and return primary sort DTC."""
        canonical_dtc_for_sort: str | None = None
        serialized_sets_fn = _get_model_var_serialized_set
        for spec_entry in self._compiled_std_vars:
            (
                var_name,
                var_lower,
                var_collapsed,
                cand_pairs,
                cand_names,
                all_lower_set,
                all_lower_tuple,
                is_dtc,
                is_birth_dtc,
                is_flag,
                is_var_exempt,
                is_var_sensitive,
                is_topic,
            ) = spec_entry
            found_key: str | None = None
            val: Any = None
            if not all_lower_set.isdisjoint(lower_rec_dict) or (
                model_cls is not None
                and not serialized_sets_fn(model_cls, all_lower_tuple).isdisjoint(rec_dict)
            ):
                found_key, val = self._resolve_candidate_value(
                    var_name,
                    var_lower,
                    cand_pairs,
                    rec_dict,
                    lower_rec_dict,
                    model_field_to_serialized,
                )
                if found_key:
                    consumed_keys.add(found_key)
                    consumed_keys.update(cand_names)
                    if model_cls is not None:
                        consumed_keys.update(all_field_aliases.get(found_key, ()))
                        consumed_keys.update(_expand_model_var_consumed(model_cls, cand_names))

            if self.terminology:
                val = self._apply_var_terminology(var_name, val)
            if is_topic:
                unmasked_topic_map[var_name] = val

            should_mask_var = (
                self.mask_phi
                and not is_var_exempt
                and (
                    is_var_sensitive
                    or (found_key is not None and self._is_sensitive_key(found_key))
                    or (
                        form_label_ctx is not None
                        and (
                            var_collapsed in form_label_ctx.sensitive_mapped_targets
                            or self._is_key_label_sensitive(var_name, form_label_ctx)
                            or (
                                found_key is not None
                                and (
                                    (
                                        not self._is_exempt_key(found_key)
                                        and _collapse_alnum_key(found_key)
                                        in form_label_ctx.sensitive_mapped_targets
                                    )
                                    or self._is_key_label_sensitive(found_key, form_label_ctx)
                                )
                            )
                        )
                    )
                )
            )
            if is_dtc:
                full_dtc = format_iso8601_dtc(val, mask_phi=False)
                if var_name == self.primary_dtc or (
                    canonical_dtc_for_sort is None and full_dtc is not None
                ):
                    canonical_dtc_for_sort = full_dtc
                if self.mask_phi and is_birth_dtc and not is_var_exempt:
                    row[var_name] = format_iso8601_dtc(val, mask_phi=True)
                elif should_mask_var:
                    row[var_name] = None
                else:
                    row[var_name] = full_dtc
            elif is_flag:
                formatted_flag = _format_sdtm_flag(val)
                row[var_name] = (
                    _MASKED_SENTINEL
                    if (should_mask_var and formatted_flag is not None)
                    else formatted_flag
                )
            elif var_name == "DVSTAT":
                formatted_dvstat = _format_sdtm_dvstat(val)
                row[var_name] = (
                    _MASKED_SENTINEL
                    if (should_mask_var and formatted_dvstat is not None)
                    else formatted_dvstat
                )
            elif var_name.endswith("SPID"):
                formatted_spid = _format_sdtm_spid(val)
                row[var_name] = (
                    _MASKED_SENTINEL
                    if (should_mask_var and formatted_spid is not None)
                    else formatted_spid
                )
            elif should_mask_var:
                row[var_name] = (
                    _MASKED_SENTINEL if (val is not None or found_key is not None) else None
                )
            else:
                row[var_name] = val
        return canonical_dtc_for_sort

    def _populate_extra_vars(
        self,
        row: dict[str, Any],
        rec_dict: dict[str, Any],
        consumed_keys: set[str],
        unmasked_topic_map: dict[str, Any],
        canonical_dtc_for_sort: str | None,
        form_label_ctx: _FormLabelContext | None = None,
    ) -> str | None:
        """Preserve non-envelope extra fields on *row* with PHI masking and DTC formatting."""
        normalized_consumed = set(map(_normalize_key, consumed_keys))
        for k, raw_v in rec_dict.items():
            if (
                k in _BASE_SDTM_EXACT_CONSUMED_KEYS
                or k in consumed_keys
                or _normalize_key(k) in normalized_consumed
            ):
                continue
            extra_val = self._apply_var_terminology(k, raw_v) if self.terminology else raw_v
            if k in self._topic_set and k not in unmasked_topic_map:
                unmasked_topic_map[k] = extra_val
            if self.mask_phi and not self._is_exempt_key(k):
                if _is_birth_dtc_key(k):
                    if canonical_dtc_for_sort is None:
                        canonical_dtc_for_sort = format_iso8601_dtc(extra_val, mask_phi=False)
                    row[k] = format_iso8601_dtc(extra_val, mask_phi=True)
                    continue
                if self._is_sensitive_key(k) or (
                    form_label_ctx is not None
                    and (
                        _collapse_alnum_key(k) in form_label_ctx.sensitive_mapped_targets
                        or self._is_key_label_sensitive(k, form_label_ctx)
                    )
                ):
                    row[k] = _MASKED_SENTINEL
                    continue
                if isinstance(extra_val, (dict, list, tuple)):
                    extra_val = _mask_value_recursive(
                        extra_val,
                        registry=self.registry,
                        collapsed_phi_keys=self.collapsed_phi_keys,
                    )
            k_lower = k.lower()
            k_upper = k.upper()
            if self.domain_clean == "DV" and k_upper == "DVSTAT":
                row[k] = _format_sdtm_dvstat(extra_val)
            elif k_upper.endswith("SPID") and len(k_upper) == 6:
                row[k] = _format_sdtm_spid(extra_val)
            elif "date" in k_lower or "time" in k_lower or "dtc" in k_lower:
                formatted_extra_dtc = format_iso8601_dtc(extra_val, mask_phi=False)
                if k_upper == self.primary_dtc or (
                    canonical_dtc_for_sort is None
                    and k_upper.endswith("DTC")
                    and formatted_extra_dtc is not None
                ):
                    canonical_dtc_for_sort = formatted_extra_dtc
                row[k] = formatted_extra_dtc
            else:
                row[k] = extra_val
        return canonical_dtc_for_sort

    def _run_enrichment_pipeline(
        self,
        rec_dict: dict[str, Any],
        *,
        rec_form_id: int | None,
        rec_form_key: str | None,
    ) -> dict[str, Any]:
        """Run ``self.pipeline.process`` with domain/form scoping and legacy fallback."""
        if self.pipeline is None:
            return rec_dict
        resolved_pipeline_fk = rec_form_key or (
            self._variable_label_index.resolve_form_key(form_id=rec_form_id)
            if self._variable_label_index is not None
            else None
        )
        try:
            enriched: dict[str, Any] = self.pipeline.process(
                rec_dict,
                mask_phi=False,
                domain=self.domain_clean,
                form_key=resolved_pipeline_fk,
            )
            return enriched
        except TypeError:
            fallback_enriched: dict[str, Any] = self.pipeline.process(rec_dict, mask_phi=False)
            return fallback_enriched

    def _resolve_usubjid(
        self,
        rec_dict: Mapping[str, Any],
        *,
        model_field_to_serialized: Mapping[str, str],
        subj_fallback: Any,
        form_label_ctx: _FormLabelContext | None,
        top_explicit_usubjid: Any = None,
    ) -> str | None:
        """Resolve and PHI-mask ``USUBJID`` consistently across full and lightweight paths."""
        explicit_usubjid = (
            top_explicit_usubjid or rec_dict.get("USUBJID") or rec_dict.get("usubjid")
        )
        usubjid_raw = (
            explicit_usubjid
            or rec_dict.get("subjectKey")
            or rec_dict.get("subject_key")
            or (
                rec_dict.get(model_field_to_serialized.get("subject_key", ""))
                if model_field_to_serialized
                else None
            )
            or (
                rec_dict.get(model_field_to_serialized.get("subjectKey", ""))
                if model_field_to_serialized
                else None
            )
            or subj_fallback
        )
        usubjid_text = str(usubjid_raw).strip() if usubjid_raw is not None else ""
        usubjid: str | None = usubjid_text if usubjid_text else None
        if (
            self.mask_phi
            and usubjid is not None
            and (
                self._usubjid_is_sensitive
                or (not explicit_usubjid and self._subject_key_is_sensitive)
                or "usubjid" in self.sensitive_mapped_targets
                or (
                    form_label_ctx is not None
                    and "usubjid" in form_label_ctx.sensitive_mapped_targets
                )
            )
        ):
            usubjid = _MASKED_SENTINEL
        return usubjid

    def _unpack_ordering_payload(
        self,
        rec: Any,
    ) -> tuple[
        Mapping[str, Any],
        type[BaseModel] | None,
        dict[str, str],
        dict[str, set[str]],
        frozenset[str] | set[str],
        Any,
        Any,
        Any,
    ]:
        """Lightweight payload view for ordering-key extraction without copying dicts when safe."""
        if not self._ordering_needs_pipeline:
            if isinstance(rec, BaseModel):
                rec_ns = rec.__dict__
                direct_rd = rec_ns.get("record_data")
                if (
                    isinstance(direct_rd, Mapping)
                    and "record_data" not in direct_rd
                    and "recordData" not in direct_rd
                ):
                    raw_record_id = rec_ns.get("record_id")
                    if raw_record_id is None:
                        raw_record_id = rec_ns.get("recordId")
                    if raw_record_id is None:
                        raw_record_id = self._resolve_fallback_record_id(rec, direct_rd)
                    subj_fallback = rec_ns.get("subject_key") or rec_ns.get("subjectKey")
                    return (
                        direct_rd,
                        None,
                        {},
                        {},
                        _BASE_SDTM_CONSUMED_KEYS,
                        raw_record_id,
                        subj_fallback,
                        None,
                    )
            elif isinstance(rec, Mapping):
                has_rd = "record_data" in rec
                has_camel_rd = "recordData" in rec
                if not has_rd and not has_camel_rd:
                    raw_record_id = self._resolve_fallback_record_id(rec, rec)
                    return (
                        rec,
                        None,
                        {},
                        {},
                        _BASE_SDTM_CONSUMED_KEYS,
                        raw_record_id,
                        None,
                        None,
                    )
                if has_camel_rd and not has_rd and isinstance(rec["recordData"], Mapping):
                    nested = rec["recordData"]
                    if (
                        "record_data" not in nested
                        and "recordData" not in nested
                        and all(
                            k == "recordData" or k in _BASE_SDTM_EXACT_CONSUMED_KEYS for k in rec
                        )
                    ):
                        top_explicit = rec.get("USUBJID") or rec.get("usubjid")
                        subj_fallback = rec.get("subjectKey") or rec.get("subject_key")
                        raw_record_id = None
                        for key in ("recordId", "record_id", "RECORD_ID"):
                            if key in rec:
                                raw_record_id = rec.get(key)
                                break
                        if raw_record_id is None:
                            for key in ("recordId", "record_id", "RECORD_ID"):
                                if key in nested:
                                    raw_record_id = nested.get(key)
                                    break
                        if raw_record_id is None:
                            raw_record_id = (
                                rec.get("recordOid")
                                or rec.get("record_oid")
                                or nested.get("recordOid")
                                or nested.get("record_oid")
                            )
                        return (
                            nested,
                            None,
                            {},
                            {},
                            _BASE_SDTM_CONSUMED_KEYS,
                            raw_record_id,
                            subj_fallback,
                            top_explicit,
                        )

        (
            rec_dict,
            model_cls,
            model_field_to_serialized,
            all_field_aliases,
            base_consumed,
            raw_record_id,
            _raw_visit_id,
            subj_fallback,
        ) = self._unpack_record_payload(rec)
        return (
            rec_dict,
            model_cls,
            model_field_to_serialized,
            all_field_aliases,
            base_consumed,
            raw_record_id,
            subj_fallback,
            None,
        )

    def extract_ordering_key(
        self,
        rec: Any,
        orig_idx: int,
    ) -> tuple[str | None, _SdtmSortKey] | None:
        """Compute ``(usubjid, sort_key)`` without building a normalized SDTM row."""
        if not self.include_deleted and _is_deleted_record(rec):
            return None

        (
            rec_dict,
            model_cls,
            model_field_to_serialized,
            all_field_aliases,
            base_consumed,
            raw_record_id,
            subj_fallback,
            top_explicit_usubjid,
        ) = self._unpack_ordering_payload(rec)

        rec_form_id: int | None = None
        rec_form_key: str | None = None
        form_ref_extracted = False
        form_label_ctx: _FormLabelContext | None = None

        def _ensure_form_label_ctx() -> _FormLabelContext | None:
            nonlocal rec_form_id, rec_form_key, form_ref_extracted, form_label_ctx
            if form_label_ctx is not None or not self._has_variable_labels:
                return form_label_ctx
            if not form_ref_extracted:
                rec_form_id, rec_form_key = extract_record_form_ref(rec)
                form_ref_extracted = True
            form_label_ctx = self._get_form_label_context(rec_form_key, rec_form_id)
            return form_label_ctx

        if self._ordering_needs_pipeline and self.pipeline is not None:
            rec_form_id, rec_form_key = extract_record_form_ref(rec)
            form_ref_extracted = True
            rec_dict = self._run_enrichment_pipeline(
                rec_dict if isinstance(rec_dict, dict) else dict(rec_dict),
                rec_form_id=rec_form_id,
                rec_form_key=rec_form_key,
            )

        if self._has_variable_labels and self._has_usubjid_label_rules:
            _ensure_form_label_ctx()

        usubjid = self._resolve_usubjid(
            rec_dict,
            model_field_to_serialized=model_field_to_serialized,
            subj_fallback=subj_fallback,
            form_label_ctx=form_label_ctx,
            top_explicit_usubjid=top_explicit_usubjid,
        )

        lower_rec_dict: dict[str, tuple[str, Any]] | None = None
        unmasked_topic_map: dict[str, Any] = {}
        canonical_dtc_for_sort: str | None = None
        ordering_consumed: set[str] | None = None
        serialized_sets_fn = _get_model_var_serialized_set
        apply_term = self._ordering_needs_terminology

        for spec_entry in self._compiled_ordering_std_vars:
            (
                var_name,
                var_lower,
                _var_collapsed,
                cand_pairs,
                cand_names,
                all_lower_set,
                all_lower_tuple,
                is_dtc,
                _is_birth_dtc,
                _is_flag,
                _is_var_exempt,
                _is_var_sensitive,
                is_topic,
            ) = spec_entry
            found_key: str | None = None
            val: Any = None
            if var_name in rec_dict:
                found_key = var_name
                val = rec_dict[var_name]
            else:
                if lower_rec_dict is None:
                    lower_rec_dict = {k.lower(): (k, v) for k, v in rec_dict.items()}
                if not all_lower_set.isdisjoint(lower_rec_dict) or (
                    model_cls is not None
                    and not serialized_sets_fn(model_cls, all_lower_tuple).isdisjoint(rec_dict)
                ):
                    found_key, val = self._resolve_candidate_value(
                        var_name,
                        var_lower,
                        cand_pairs,
                        rec_dict if isinstance(rec_dict, dict) else dict(rec_dict),
                        lower_rec_dict,
                        model_field_to_serialized,
                    )
            if found_key:
                if ordering_consumed is None:
                    ordering_consumed = set()
                ordering_consumed.add(found_key)
                ordering_consumed.update(cand_names)
                if model_cls is not None:
                    ordering_consumed.update(all_field_aliases.get(found_key, ()))
                    ordering_consumed.update(_expand_model_var_consumed(model_cls, cand_names))

            if apply_term:
                val = self._apply_var_terminology(var_name, val)
            if is_topic:
                unmasked_topic_map[var_name] = val
            if is_dtc:
                full_dtc = format_iso8601_dtc(val, mask_phi=False)
                if var_name == self.primary_dtc or (
                    canonical_dtc_for_sort is None and full_dtc is not None
                ):
                    canonical_dtc_for_sort = full_dtc

        if not (
            self._all_topics_in_std
            and self._primary_dtc_in_std
            and canonical_dtc_for_sort is not None
        ):
            consumed_keys: set[str] = set(base_consumed)
            consumed_keys.update(("RECORD_ID", "VISITNUM", "visitnum"))
            if not self.include_seq:
                consumed_keys.update(("DMSEQ", "dmseq"))
            if ordering_consumed:
                consumed_keys.update(ordering_consumed)
            normalized_consumed = set(map(_normalize_key, consumed_keys))

            for k, raw_v in rec_dict.items():
                if (
                    k in _BASE_SDTM_EXACT_CONSUMED_KEYS
                    or k in consumed_keys
                    or _normalize_key(k) in normalized_consumed
                    or k.lower() in self._non_ordering_std_all_lower
                ):
                    continue
                is_extra_topic = k in self._topic_set and k not in unmasked_topic_map
                k_upper = k.upper()
                is_birth = _is_birth_dtc_key(k)
                is_extra_dtc = is_birth or k_upper == self.primary_dtc or k_upper.endswith("DTC")
                if not is_extra_topic and not is_extra_dtc:
                    continue

                extra_val = self._apply_var_terminology(k, raw_v) if apply_term else raw_v
                if is_extra_topic:
                    unmasked_topic_map[k] = extra_val
                if not is_extra_dtc:
                    continue

                if self.mask_phi and not self._is_exempt_key(k):
                    if is_birth:
                        if canonical_dtc_for_sort is None:
                            canonical_dtc_for_sort = format_iso8601_dtc(extra_val, mask_phi=False)
                        continue
                    active_ctx = _ensure_form_label_ctx() if self._has_variable_labels else None
                    if self._is_sensitive_key(k) or (
                        active_ctx is not None
                        and (
                            _collapse_alnum_key(k) in active_ctx.sensitive_mapped_targets
                            or self._is_key_label_sensitive(k, active_ctx)
                        )
                    ):
                        continue

                k_lower = k.lower()
                if "date" in k_lower or "time" in k_lower or "dtc" in k_lower:
                    formatted_extra_dtc = format_iso8601_dtc(extra_val, mask_phi=False)
                    if k_upper == self.primary_dtc or (
                        canonical_dtc_for_sort is None
                        and k_upper.endswith("DTC")
                        and formatted_extra_dtc is not None
                    ):
                        canonical_dtc_for_sort = formatted_extra_dtc

        topic_vals = tuple(map(unmasked_topic_map.get, self.topic_vars))
        sort_key: _SdtmSortKey = (
            _dtc_sort_key(canonical_dtc_for_sort),
            _topic_sort_key(topic_vals),
            _record_id_sort_key(raw_record_id),
            orig_idx,
        )
        return usubjid, sort_key

    def prepare_record(self, rec: Any, orig_idx: int) -> _PreparedSdtmRow | None:
        """Normalize a single clinical record and compute its Subject-group sort key."""
        if not self.include_deleted and _is_deleted_record(rec):
            return None

        (
            rec_dict,
            model_cls,
            model_field_to_serialized,
            all_field_aliases,
            base_consumed,
            raw_record_id,
            raw_visit_id,
            subj_fallback,
        ) = self._unpack_record_payload(rec)

        need_pipeline = self.pipeline is not None and (
            self.has_enrichment_transforms or not hasattr(self.pipeline, "terminology")
        )
        rec_form_id: int | None = None
        rec_form_key: str | None = None
        if need_pipeline or self._has_variable_labels:
            rec_form_id, rec_form_key = extract_record_form_ref(rec)
        form_label_ctx: _FormLabelContext | None = (
            self._get_form_label_context(rec_form_key, rec_form_id)
            if self._has_variable_labels
            else None
        )
        if need_pipeline and self.pipeline is not None:
            rec_dict = self._run_enrichment_pipeline(
                rec_dict,
                rec_form_id=rec_form_id,
                rec_form_key=rec_form_key,
            )

        usubjid = self._resolve_usubjid(
            rec_dict,
            model_field_to_serialized=model_field_to_serialized,
            subj_fallback=subj_fallback,
            form_label_ctx=form_label_ctx,
        )

        row: dict[str, Any] = {
            "STUDYID": self.study_key,
            "DOMAIN": self.domain_clean,
            "USUBJID": usubjid,
        }
        if self.include_seq:
            row[self.seq_var] = 0

        consumed_keys: set[str] = set(base_consumed)
        consumed_keys.update(("RECORD_ID", "VISITNUM", "visitnum"))
        if not self.include_seq:
            consumed_keys.update(("DMSEQ", "dmseq"))

        lower_rec_dict = {k.lower(): (k, v) for k, v in rec_dict.items()}
        unmasked_topic_map: dict[str, Any] = {}
        canonical_dtc_for_sort = self._populate_std_vars(
            row,
            rec_dict,
            lower_rec_dict,
            consumed_keys,
            unmasked_topic_map,
            model_cls,
            model_field_to_serialized,
            all_field_aliases,
            form_label_ctx=form_label_ctx,
        )
        canonical_dtc_for_sort = self._populate_extra_vars(
            row,
            rec_dict,
            consumed_keys,
            unmasked_topic_map,
            canonical_dtc_for_sort,
            form_label_ctx=form_label_ctx,
        )

        if self.domain_clean != "DM":
            explicit_vnum = (
                rec_dict.get("VISITNUM") if "VISITNUM" in rec_dict else rec_dict.get("visitnum")
            )
            norm_vnum = _normalize_positive_visitnum(
                explicit_vnum if explicit_vnum is not None else raw_visit_id
            )
            if norm_vnum is not None:
                row["VISITNUM"] = norm_vnum

        if self.preserve_record_id and raw_record_id is not None:
            row["RECORD_ID"] = raw_record_id

        record_id_key = (
            str(raw_record_id).strip()
            if raw_record_id is not None
            and not isinstance(raw_record_id, bool)
            and str(raw_record_id).strip()
            else None
        )
        topic_vals = tuple(map(unmasked_topic_map.get, self.topic_vars))
        sort_key = (
            _dtc_sort_key(canonical_dtc_for_sort),
            _topic_sort_key(topic_vals),
            _record_id_sort_key(raw_record_id),
            orig_idx,
        )
        return _PreparedSdtmRow(
            usubjid=usubjid,
            sort_key=sort_key,
            row=row,
            record_id=raw_record_id,
            record_id_key=record_id_key,
        )

    def finalize_subject_group(
        self,
        group: list[_PreparedSdtmRow],
        seq_counters: dict[str, int],
        record_seqs: dict[str, int] | None = None,
        *,
        seq_overrides: Mapping[Any, int] | None = None,
        lineage_out: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Sort a Subject's normalized rows and stamp sequential <DOM>SEQ values."""
        group.sort(key=lambda item: item.sort_key)
        overrides_has_scoped = _mapping_has_scoped_seq_keys(seq_overrides)
        record_seqs_has_scoped = _mapping_has_scoped_seq_keys(record_seqs)

        if self.include_seq and (seq_overrides or record_seqs):
            for item in group:
                subj_counter_key = item.usubjid or ""
                rk = item.record_id_key or _canonical_record_id_key(item.record_id)
                if rk is not None:
                    ov_val = _lookup_scoped_seq_value(
                        seq_overrides,
                        domain=self.domain_clean,
                        usubjid=subj_counter_key,
                        rec_id_key=rk,
                        has_scoped_keys=overrides_has_scoped,
                    )
                    if ov_val is not None:
                        seq_counters[subj_counter_key] = max(
                            seq_counters.get(subj_counter_key, 0),
                            ov_val,
                        )
                    rs_val = _lookup_scoped_seq_value(
                        record_seqs,
                        domain=self.domain_clean,
                        usubjid=subj_counter_key,
                        rec_id_key=rk,
                        has_scoped_keys=record_seqs_has_scoped or overrides_has_scoped,
                    )
                    if rs_val is not None:
                        seq_counters[subj_counter_key] = max(
                            seq_counters.get(subj_counter_key, 0),
                            rs_val,
                        )
        rows: list[dict[str, Any]] = []
        for item in group:
            subj_counter_key = item.usubjid or ""
            rec_id_key = item.record_id_key or _canonical_record_id_key(item.record_id)
            assigned_seq: int | None = None
            if self.include_seq:
                override_seq: int | None = None
                if rec_id_key is not None:
                    override_seq = _lookup_scoped_seq_value(
                        seq_overrides,
                        domain=self.domain_clean,
                        usubjid=subj_counter_key,
                        rec_id_key=rec_id_key,
                        has_scoped_keys=overrides_has_scoped,
                    )
                    if override_seq is None:
                        override_seq = _lookup_scoped_seq_value(
                            record_seqs,
                            domain=self.domain_clean,
                            usubjid=subj_counter_key,
                            rec_id_key=rec_id_key,
                            has_scoped_keys=record_seqs_has_scoped or overrides_has_scoped,
                        )

                if override_seq is not None:
                    assigned_seq = override_seq
                    seq_counters[subj_counter_key] = max(
                        seq_counters.get(subj_counter_key, 0),
                        assigned_seq,
                    )
                else:
                    assigned_seq = seq_counters.get(subj_counter_key, 0) + 1
                    seq_counters[subj_counter_key] = assigned_seq

                if record_seqs is not None and rec_id_key is not None:
                    scoped_rs_key = format_scoped_seq_override_key(
                        self.domain_clean, subj_counter_key, rec_id_key
                    )
                    record_seqs[scoped_rs_key] = assigned_seq
                    record_seqs_has_scoped = True
                item.row[self.seq_var] = assigned_seq
            if lineage_out is not None and rec_id_key is not None:
                entry_payload: dict[str, Any] = {
                    "study_id": self.study_key,
                    "domain": self.domain_clean,
                    "usubjid": item.usubjid,
                    "seq_col": self.seq_var if self.include_seq else None,
                    "seq_val": assigned_seq if self.include_seq else None,
                }
                if self.domain_clean == "DM":
                    entry_payload["dm_row"] = {
                        k: v for k, v in item.row.items() if k != "RECORD_ID"
                    }
                lineage_out[rec_id_key] = entry_payload
            rows.append(item.row)
        if self.domain_clean == "DM":
            return deduplicate_sdtm_rows(rows)
        return rows

    def rows_to_dataframe(self, rows: list[dict[str, Any]]) -> pd.DataFrame:
        """Build a column-ordered SDTM DataFrame from finalized rows."""
        if not rows:
            empty_cols = (
                [*self.std_vars, "RECORD_ID"] if self.preserve_record_id else list(self.std_vars)
            )
            empty_df = pd.DataFrame(columns=empty_cols)
            empty_df.attrs["imednet_sdtm_redacted"] = bool(self.mask_phi)
            return empty_df
        df = pd.DataFrame(rows)
        cols = [c for c in self.std_vars if c in df.columns]
        extra_cols = [c for c in df.columns if c not in self.std_vars]
        out = df[cols + extra_cols]
        out.attrs["imednet_sdtm_redacted"] = bool(self.mask_phi)
        return out


def format_scoped_seq_override_key(domain: str, usubjid: str, record_id: str) -> str:
    """Format a canonical ``(domain, usubjid, record_id)`` key for ``seq_overrides``."""
    return f"{domain.strip().upper()}:{usubjid}:{record_id}"


def _mapping_has_scoped_seq_keys(mapping: Mapping[Any, int] | None) -> bool:
    """Return True when ``mapping`` contains tuple or ``domain:usubjid:record_id`` keys."""
    if not mapping:
        return False
    keys_iter = dict.keys(mapping) if isinstance(mapping, dict) else mapping.keys()
    return any(
        (isinstance(k, tuple) and len(k) == 3) or (isinstance(k, str) and k.count(":") >= 2)
        for k in keys_iter
    )


def _lookup_scoped_seq_value(
    mapping: Mapping[Any, int] | None,
    *,
    domain: str,
    usubjid: str,
    rec_id_key: str,
    has_scoped_keys: bool,
) -> int | None:
    """Look up a sequence override scoped by ``(domain, usubjid, record_id)``."""
    if not mapping:
        return None
    dom_clean = domain.strip().upper()
    tuple_key = (dom_clean, usubjid, rec_id_key)
    scoped_str_key = format_scoped_seq_override_key(dom_clean, usubjid, rec_id_key)

    if isinstance(mapping, dict):
        if dict.__contains__(mapping, tuple_key):
            return int(dict.__getitem__(mapping, tuple_key))
        if dict.__contains__(mapping, scoped_str_key):
            return int(dict.__getitem__(mapping, scoped_str_key))
        if not has_scoped_keys and dict.__contains__(mapping, rec_id_key):
            return int(dict.__getitem__(mapping, rec_id_key))
        return None

    if tuple_key in mapping:
        return int(mapping[tuple_key])
    if scoped_str_key in mapping:
        return int(mapping[scoped_str_key])
    if not has_scoped_keys and rec_id_key in mapping:
        return int(mapping[rec_id_key])
    return None


def _emit_subject_group_frames(
    emit_buffer: list[dict[str, Any]],
    subj_rows: list[dict[str, Any]],
    *,
    chunk_size: int,
    normalizer: _SdtmNormalizer,
) -> Iterator[pd.DataFrame]:
    """Append finalized rows for one Subject and yield chunk-bounded DataFrames without splitting Subjects unnecessarily."""
    if emit_buffer and len(emit_buffer) + len(subj_rows) > chunk_size:
        yield normalizer.rows_to_dataframe(list(emit_buffer))
        emit_buffer.clear()
    emit_buffer.extend(subj_rows)
    while len(emit_buffer) >= chunk_size:
        batch = emit_buffer[:chunk_size]
        del emit_buffer[:chunk_size]
        yield normalizer.rows_to_dataframe(batch)


def _iter_sorted_sdtm_frames(
    records: Iterable[Any],
    normalizer: _SdtmNormalizer,
    *,
    chunk_size: int,
    seq_counters: dict[str, int],
    source_is_ordered: bool = False,
    seq_overrides: Mapping[Any, int] | None = None,
    lineage_out: dict[str, dict[str, Any]] | None = None,
) -> Iterator[pd.DataFrame]:
    """Yield bounded SDTM DataFrames grouped by USUBJID with continuous sequence counters."""
    effective_ordered = bool(source_is_ordered and not normalizer.remaps_usubjid)
    if not effective_ordered:
        grouped: dict[str, list[_PreparedSdtmRow]] = {}
        for idx, rec in enumerate(records):
            prepared = normalizer.prepare_record(rec, idx)
            if prepared is not None:
                grouped.setdefault(prepared.usubjid or "", []).append(prepared)
        emit_rows: list[dict[str, Any]] = []
        for usubjid in sorted(grouped):
            subj_rows = normalizer.finalize_subject_group(
                grouped[usubjid],
                seq_counters,
                seq_overrides=seq_overrides,
                lineage_out=lineage_out,
            )
            yield from _emit_subject_group_frames(
                emit_rows,
                subj_rows,
                chunk_size=chunk_size,
                normalizer=normalizer,
            )
        if emit_rows:
            yield normalizer.rows_to_dataframe(emit_rows)
        return

    current_group: list[_PreparedSdtmRow] = []
    last_usubjid: str | None = None
    emit_buffer: list[dict[str, Any]] = []

    for orig_idx, rec in enumerate(records):
        prepared = normalizer.prepare_record(rec, orig_idx)
        if prepared is None:
            continue
        cur_subj_key = prepared.usubjid or ""

        if last_usubjid is None:
            last_usubjid = cur_subj_key
            current_group = [prepared]
            continue

        if cur_subj_key == last_usubjid:
            current_group.append(prepared)
            continue

        if cur_subj_key < last_usubjid:
            raise ValueError(
                f"Non-monotonic USUBJID order in SDTM stream with source_is_ordered=True: "
                f"{prepared.usubjid!r} arrived after {last_usubjid!r}."
            )

        subj_rows = normalizer.finalize_subject_group(
            current_group,
            seq_counters,
            seq_overrides=seq_overrides,
            lineage_out=lineage_out,
        )
        current_group = [prepared]
        last_usubjid = cur_subj_key
        yield from _emit_subject_group_frames(
            emit_buffer,
            subj_rows,
            chunk_size=chunk_size,
            normalizer=normalizer,
        )

    if current_group:
        subj_rows = normalizer.finalize_subject_group(
            current_group,
            seq_counters,
            seq_overrides=seq_overrides,
            lineage_out=lineage_out,
        )
        yield from _emit_subject_group_frames(
            emit_buffer,
            subj_rows,
            chunk_size=chunk_size,
            normalizer=normalizer,
        )
    if emit_buffer:
        yield normalizer.rows_to_dataframe(emit_buffer)


def _resolve_sdtm_pipeline(
    study_key: str,
    pipeline: Any = _UNSET_PIPELINE,
    enrichment_pipeline: Any = _UNSET_PIPELINE,
) -> Any | None:
    """Resolve an EnrichmentPipeline from explicit args or StudyConfiguration."""
    if enrichment_pipeline is not _UNSET_PIPELINE:
        return enrichment_pipeline
    if pipeline is not _UNSET_PIPELINE:
        return pipeline
    from imednet.integrations.enrichment import resolve_enrichment_pipeline

    return resolve_enrichment_pipeline(study_key)


class _SdtmSubjectStreamOrderer:
    """Shared state and sorting helpers for subject-ordered SDTM record streams."""

    def __init__(
        self,
        *,
        study_key: str,
        sdtm_domain: str | None = None,
        form_domain_map: Mapping[Any, str] | None = None,
        study_config: Any | None = None,
        pipeline: Any = _UNSET_PIPELINE,
        mask_phi: bool = True,
        source_is_ordered: bool = False,
        variable_label_index: VariableLabelIndex | None = None,
        variable_labels: Mapping[str, str] | None = None,
        variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    ) -> None:
        self.study_key = study_key
        self.form_domain_map = form_domain_map
        self.mask_phi = mask_phi
        self.variable_label_index = _resolve_variable_label_index(
            variable_label_index,
            variable_labels,
            variable_labels_by_form,
        )
        self.resolved_pipeline = _resolve_sdtm_pipeline(study_key, pipeline)
        resolved_cfg = study_config
        if resolved_cfg is None and self.resolved_pipeline is not None:
            resolved_cfg = getattr(self.resolved_pipeline, "config", None)
        self.cfg_lookup = _extract_study_config_form_domains(
            study_config=resolved_cfg,
            study_key=study_key if resolved_cfg is None else None,
        )
        self.target_dom = (
            resolve_sdtm_domain(sdtm_domain, fallback="")
            if isinstance(sdtm_domain, str) and sdtm_domain.strip()
            else ""
        )
        self.normalizers: dict[str, _SdtmNormalizer] = {}

        remaps_usubjid = False
        all_rules = (
            getattr(self.resolved_pipeline, "all_mappings", None)
            if self.resolved_pipeline is not None
            else None
        )
        if all_rules is None and self.resolved_pipeline is not None:
            mappings_dict = getattr(self.resolved_pipeline, "mappings", None)
            if isinstance(mappings_dict, Mapping):
                all_rules = list(mappings_dict.values())
        if all_rules:
            for rule in all_rules:
                if (
                    getattr(rule, "target_field", None)
                    and str(rule.target_field).strip().upper() == "USUBJID"
                ):
                    remaps_usubjid = True
                    break

        self.effective_ordered = bool(source_is_ordered and not remaps_usubjid)
        self._next_idx: int = 0
        self._current_usubjid: str | None = None
        self._current_entries: list[_SdtmOrderEntry] = []
        self._yielded_any: bool = False
        self._buffered_groups: dict[str, list[_SdtmOrderEntry]] | None = None

    @property
    def is_buffering(self) -> bool:
        """Return True when the orderer is buffering all subjects prior to final emission."""
        return self._buffered_groups is not None

    def begin_stream(self, *, materialize_all: bool = False) -> None:
        """Reset subject-boundary state machine for a new record stream."""
        self._next_idx = 0
        self._current_usubjid = None
        self._current_entries = []
        self._yielded_any = False
        self._buffered_groups = {} if (materialize_all or not self.effective_ordered) else None

    def _get_normalizer(self, dom: str) -> _SdtmNormalizer:
        norm = self.normalizers.get(dom)
        if norm is None:
            norm = _SdtmNormalizer(
                domain=dom,
                study_key=self.study_key,
                include_deleted=True,
                mask_phi=self.mask_phi,
                pipeline=self.resolved_pipeline,
                variable_label_index=self.variable_label_index,
            )
            self.normalizers[dom] = norm
        return norm

    def _resolve_rec_domain(self, rec: Any) -> str:
        if self.target_dom:
            return self.target_dom
        dom = resolve_form_sdtm_domain(
            rec,
            form_domain_map=self.form_domain_map,
            _cfg_lookup=self.cfg_lookup,
            fallback="",
        )
        if dom:
            return dom
        _, fk = extract_record_form_ref(rec)
        return resolve_sdtm_domain(fk, fallback="AE")

    def prepare_entry(self, rec: Any, idx: int) -> _SdtmOrderEntry:
        dom = self._resolve_rec_domain(rec)
        norm = self._get_normalizer(dom)
        extracted = norm.extract_ordering_key(rec, idx)
        if extracted is not None:
            usubjid, sort_key = extracted
            return (usubjid or "", dom, sort_key, idx, rec)
        usubj, rec_id_sk = _extract_stream_usubjid_and_id(rec)
        fallback_sk: _SdtmSortKey = (_dtc_sort_key(None), (), rec_id_sk, idx)
        return (usubj, dom, fallback_sk, idx, rec)

    def _advance_state(self, entry: _SdtmOrderEntry) -> list[_SdtmOrderEntry] | None:
        usubjid = entry[0]
        if self._buffered_groups is not None:
            self._buffered_groups.setdefault(usubjid, []).append(entry)
            return None

        if self._current_usubjid is None:
            self._current_usubjid = usubjid
            self._current_entries = [entry]
            return None

        if usubjid == self._current_usubjid:
            self._current_entries.append(entry)
            return None

        if usubjid < self._current_usubjid:
            if not self._yielded_any:
                self._buffered_groups = {
                    self._current_usubjid: self._current_entries,
                }
                self._buffered_groups.setdefault(usubjid, []).append(entry)
                self._current_usubjid = None
                self._current_entries = []
                return None
            raise ValueError(
                f"Non-monotonic USUBJID order in SDTM stream with source_is_ordered=True: "
                f"{usubjid!r} arrived after {self._current_usubjid!r}."
            )

        finished = self._current_entries
        self._current_usubjid = usubjid
        self._current_entries = [entry]
        self._yielded_any = True
        return finished

    def ingest_record(self, rec: Any) -> list[_SdtmOrderEntry] | None:
        """Prepare *rec* and advance the subject-boundary state machine."""
        entry = self.prepare_entry(rec, self._next_idx)
        self._next_idx += 1
        return self._advance_state(entry)

    def ingest_chunk(self, recs: Sequence[Any]) -> None:
        """Prepare and buffer a bounded chunk of records when ``is_buffering`` is True."""
        buffered = self._buffered_groups
        if buffered is None:
            raise RuntimeError("ingest_chunk requires buffering mode")
        idx = self._next_idx
        for rec in recs:
            entry = self.prepare_entry(rec, idx)
            idx += 1
            buffered.setdefault(entry[0], []).append(entry)
        self._next_idx = idx

    def finish_stream(self) -> list[list[_SdtmOrderEntry]]:
        """Flush remaining subject groups in sorted ``USUBJID`` order."""
        if self._buffered_groups is not None:
            groups = [self._buffered_groups[subj_key] for subj_key in sorted(self._buffered_groups)]
            self._buffered_groups = None
            return groups
        if self._current_entries:
            final_entries = self._current_entries
            self._current_entries = []
            self._current_usubjid = None
            return [final_entries]
        return []

    @staticmethod
    def sort_subject_entries(
        entries: list[_SdtmOrderEntry],
    ) -> Iterator[Any]:
        if len(entries) <= 1:
            for item in entries:
                yield item[4]
            return
        by_dom: dict[str, list[_SdtmOrderEntry]] = {}
        dom_order: list[str] = []
        for entry in entries:
            d = entry[1]
            if d not in by_dom:
                by_dom[d] = []
                dom_order.append(d)
            by_dom[d].append(entry)
        if len(dom_order) == 1:
            single = by_dom[dom_order[0]]
            single.sort(key=lambda e: e[2])
            for item in single:
                yield item[4]
            return
        for d in dom_order:
            d_items = by_dom[d]
            d_items.sort(key=lambda e: e[2])
            for item in d_items:
                yield item[4]

    @classmethod
    def sort_subject_entries_list(cls, entries: list[_SdtmOrderEntry]) -> list[Any]:
        """Materialize ``sort_subject_entries`` into a list for thread-offloaded sorting."""
        return list(cls.sort_subject_entries(entries))

    @classmethod
    def sort_subject_groups(cls, groups: Sequence[list[_SdtmOrderEntry]]) -> list[Any]:
        """Sort and flatten a batch of subject entry groups into raw clinical records."""
        out: list[Any] = []
        for group in groups:
            out.extend(cls.sort_subject_entries(group))
        return out


async def _async_sort_subject_entries(
    orderer: _SdtmSubjectStreamOrderer,
    entries: list[_SdtmOrderEntry],
) -> list[Any]:
    if len(entries) >= _ASYNC_ORDER_INLINE_THRESHOLD:
        return await maybe_to_thread(orderer.sort_subject_entries_list, entries)
    return orderer.sort_subject_entries_list(entries)


async def _async_emit_subject_groups(
    orderer: _SdtmSubjectStreamOrderer,
    groups: list[list[_SdtmOrderEntry]],
) -> AsyncIterator[Any]:
    batch: list[list[_SdtmOrderEntry]] = []
    batch_entries = 0
    for grp in groups:
        batch.append(grp)
        batch_entries += len(grp)
        if batch_entries >= _ASYNC_ORDER_CHUNK_SIZE:
            sorted_recs = await maybe_to_thread(orderer.sort_subject_groups, batch)
            for sorted_rec in sorted_recs:
                yield sorted_rec
            batch = []
            batch_entries = 0
    if batch:
        if batch_entries >= _ASYNC_ORDER_INLINE_THRESHOLD:
            sorted_recs = await maybe_to_thread(orderer.sort_subject_groups, batch)
        else:
            sorted_recs = orderer.sort_subject_groups(batch)
        for sorted_rec in sorted_recs:
            yield sorted_rec


def iter_subject_ordered_sdtm_records(
    records: Iterable[Any],
    *,
    study_key: str,
    sdtm_domain: str | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
    study_config: Any | None = None,
    pipeline: Any = _UNSET_PIPELINE,
    mask_phi: bool = True,
    source_is_ordered: bool = False,
    variable_label_index: VariableLabelIndex | None = None,
    variable_labels: Mapping[str, str] | None = None,
    variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
) -> Iterator[Any]:
    """Yield active Study Records grouped by Subject and ordered chronologically per SDTM domain.

    When ``source_is_ordered`` is ``True`` (upstream pagination uses ``_SDTM_RECORDS_SORT``
    and ``StudyConfiguration`` does not remap ``USUBJID``), buffers at most one Subject's
    Records in memory at a time so streaming ``batch_size=1`` / ``chunk_size=1`` exports
    assign identical ``<DOM>SEQ`` values to full-batch runs.
    """
    orderer = _SdtmSubjectStreamOrderer(
        study_key=study_key,
        sdtm_domain=sdtm_domain,
        form_domain_map=form_domain_map,
        study_config=study_config,
        pipeline=pipeline,
        mask_phi=mask_phi,
        source_is_ordered=source_is_ordered,
        variable_label_index=variable_label_index,
        variable_labels=variable_labels,
        variable_labels_by_form=variable_labels_by_form,
    )
    orderer.begin_stream(materialize_all=isinstance(records, (list, tuple)))

    for rec in records:
        finished = orderer.ingest_record(rec)
        if finished is not None:
            yield from orderer.sort_subject_entries(finished)

    for group in orderer.finish_stream():
        yield from orderer.sort_subject_entries(group)


async def async_iter_subject_ordered_sdtm_records(
    records: AsyncIterable[Any] | Iterable[Any],
    *,
    study_key: str,
    sdtm_domain: str | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
    study_config: Any | None = None,
    pipeline: Any = _UNSET_PIPELINE,
    mask_phi: bool = True,
    source_is_ordered: bool = False,
    variable_label_index: VariableLabelIndex | None = None,
    variable_labels: Mapping[str, str] | None = None,
    variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
) -> AsyncIterator[Any]:
    """Asynchronously yield Study Records grouped by Subject and ordered chronologically per domain."""
    orderer = _SdtmSubjectStreamOrderer(
        study_key=study_key,
        sdtm_domain=sdtm_domain,
        form_domain_map=form_domain_map,
        study_config=study_config,
        pipeline=pipeline,
        mask_phi=mask_phi,
        source_is_ordered=source_is_ordered,
        variable_label_index=variable_label_index,
        variable_labels=variable_labels,
        variable_labels_by_form=variable_labels_by_form,
    )
    orderer.begin_stream(materialize_all=isinstance(records, (list, tuple)))

    chunk: list[Any] = []
    inline_sync_count = 0

    async def _flush_ingest_chunk() -> None:
        if not chunk:
            return
        to_process = chunk.copy()
        chunk.clear()
        if len(to_process) >= _ASYNC_ORDER_INLINE_THRESHOLD:
            await maybe_to_thread(orderer.ingest_chunk, to_process)
        else:
            orderer.ingest_chunk(to_process)

    if isinstance(records, AsyncIterable):
        async for rec in records:
            if orderer.is_buffering:
                chunk.append(rec)
                if len(chunk) >= _ASYNC_ORDER_CHUNK_SIZE:
                    await _flush_ingest_chunk()
                continue
            finished = orderer.ingest_record(rec)
            if finished is not None:
                for sorted_rec in await _async_sort_subject_entries(orderer, finished):
                    yield sorted_rec
    else:
        for rec in records:
            if orderer.is_buffering:
                chunk.append(rec)
                if len(chunk) >= _ASYNC_ORDER_CHUNK_SIZE:
                    await _flush_ingest_chunk()
                continue
            finished = orderer.ingest_record(rec)
            inline_sync_count += 1
            if finished is not None:
                for sorted_rec in await _async_sort_subject_entries(orderer, finished):
                    yield sorted_rec
                inline_sync_count = 0
            elif inline_sync_count >= _ASYNC_ORDER_CHUNK_SIZE:
                await asyncio.sleep(0)
                inline_sync_count = 0

    await _flush_ingest_chunk()
    remaining_groups = orderer.finish_stream()
    async for sorted_rec in _async_emit_subject_groups(orderer, remaining_groups):
        yield sorted_rec


def get_sdtm_domain_variables(domain: str) -> list[str]:
    """Return standard uppercase SDTM variable list for ``domain``."""
    domain_clean = resolve_sdtm_domain(domain)
    spec = SDTM_DOMAIN_SPECS.get(domain_clean)
    if spec is not None:
        return list(spec["variables"])
    if domain_clean == "DM":
        return ["STUDYID", "DOMAIN", "USUBJID"]
    return ["STUDYID", "DOMAIN", "USUBJID", f"{domain_clean}SEQ"]


_LEGACY_DD_DEVICE_KEYS_LOWER: frozenset[str] = frozenset(
    {
        "ddterm",
        "dd_term",
        "ddcategory",
        "dd_category",
        "ddcat",
        "ddserious",
        "dd_serious",
        "ddser",
        "dddate",
        "dd_date",
        "ddstdtc",
        "ddoccurred",
        "dd_occurred",
        "ddrelationship",
        "dd_relationship",
        "ddrel",
        "ddactiontaken",
        "dd_action_taken",
        "ddacn",
    }
)
_FINDINGS_DD_KEYS_LOWER: frozenset[str] = frozenset(
    {
        "ddtestcd",
        "dd_test_cd",
        "dd_testcd",
        "ddtest",
        "dd_test",
        "ddorres",
        "dd_orres",
        "ddresult",
        "dd_result",
        "dddtc",
        "dd_dtc",
    }
)


def classify_dd_domain_fields(
    fields: Iterable[str],
) -> Literal["findings", "legacy_device", "unknown"]:
    """Classify field names under SDTM domain ``DD``.

    Returns ``"findings"`` if any CDISC SDTMIG v3.3 Findings Death Details key
    (e.g. ``DDTESTCD``, ``DDTEST``, ``DDORRES``, ``DDDTC``) is present,
    ``"legacy_device"`` if legacy Device Deficiency keys (e.g. ``ddTerm``,
    ``ddCategory``, ``ddSerious``, ``ddDate``) are present without Findings
    keys, or ``"unknown"`` otherwise.
    """
    lower_keys = {str(k).lower() for k in fields}
    if lower_keys & _FINDINGS_DD_KEYS_LOWER:
        return "findings"
    if lower_keys & _LEGACY_DD_DEVICE_KEYS_LOWER:
        return "legacy_device"
    return "unknown"


def _resolve_dd_legacy_spec_if_needed(
    domain: str,
    records: Sequence[Any],
    *,
    include_deleted: bool,
) -> Mapping[str, Any] | None:
    """Detect legacy device-deficiency inputs passed to ``domain='DD'`` and emit a deprecation warning."""
    if not isinstance(domain, str) or domain.strip().upper() != "DD":
        return None
    has_legacy_device = False
    has_spid = False
    for rec in records:
        if not include_deleted and _is_deleted_record(rec):
            continue
        if type(rec).__name__ == "DeviceDeficiency":
            has_legacy_device = True
            continue
        payload: Mapping[str, Any] | None = None
        if isinstance(rec, Mapping):
            rd = rec.get("record_data") or rec.get("recordData")
            payload = rd if isinstance(rd, Mapping) else rec
        else:
            rd_attr = getattr(rec, "record_data", None)
            if isinstance(rd_attr, Mapping):
                payload = rd_attr
            elif isinstance(rec, BaseModel):
                payload = rec.__dict__
        if isinstance(payload, Mapping):
            classification = classify_dd_domain_fields(payload)
            if classification == "findings":
                return None
            if classification == "legacy_device":
                has_legacy_device = True
            if {str(k).lower() for k in payload} & {"ddspid", "dd_spid", "spid"}:
                has_spid = True
    if not has_legacy_device:
        return None
    warnings.warn(
        "Passing legacy device deficiency inputs (ddTerm/ddSerious/DeviceDeficiency) to SDTM "
        "domain 'DD' is deprecated; use domain 'DE' (Device Events) because 'DD' is the Death "
        "Details Findings domain in CDISC SDTMIG v3.3.",
        DeprecationWarning,
        stacklevel=3,
    )
    if has_spid:
        spec_with_spid = dict(_LEGACY_DD_DEVICE_SPEC)
        spec_with_spid["variables"] = [*_LEGACY_DD_DEVICE_SPEC["variables"], "DDSPID"]
        return spec_with_spid
    return _LEGACY_DD_DEVICE_SPEC


def transform_records_to_sdtm_rows(
    records: Iterable[Any],
    domain: str,
    study_key: str,
    *,
    include_deleted: bool = False,
    mask_phi: bool = True,
    seq_counters: dict[str, int] | None = None,
    record_seqs: dict[str, int] | None = None,
    preserve_record_id: bool = False,
    seq_overrides: Mapping[str, int] | None = None,
    lineage_out: dict[str, dict[str, Any]] | None = None,
    phi_keys: Iterable[str] | None = None,
    registry: SensitivityRegistry | None = None,
    pipeline: Any = _UNSET_PIPELINE,
    enrichment_pipeline: Any = _UNSET_PIPELINE,
    variable_labels: Mapping[str, str] | None = None,
    variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    variable_label_index: VariableLabelIndex | None = None,
) -> list[dict[str, Any]]:
    """Transform clinical records into normalized CDISC SDTM row dictionaries.

    Applies ``SensitivityRegistry`` and custom ``phi_keys`` / ``EnrichmentPipeline``
    masking (including optional form-scoped or study-wide ``variable_labels``
    sensitivity checks) *before* constructing ``USUBJID`` or mapping SDTM domain
    variables, redacts masked ``BRTHDTC`` values to 4-digit ISO 8601 years or
    ``None``, sorts records per subject by ``(--DTC, topic_vars, recordId)``,
    omits ``DMSEQ`` on ``DM``, and maintains per-``USUBJID`` sequence counters
    across streaming batches when ``seq_counters`` is supplied.
    """
    records_seq: Iterable[Any] = records
    spec_override: Mapping[str, Any] | None = None
    if isinstance(domain, str) and domain.strip().upper() == "DD":
        materialized = records if isinstance(records, Sequence) else list(records)
        records_seq = materialized
        spec_override = _resolve_dd_legacy_spec_if_needed(
            domain,
            materialized,
            include_deleted=include_deleted,
        )

    resolved_pipeline = _resolve_sdtm_pipeline(study_key, pipeline, enrichment_pipeline)
    normalizer = _SdtmNormalizer(
        domain=domain,
        study_key=study_key,
        include_deleted=include_deleted,
        mask_phi=mask_phi,
        pipeline=resolved_pipeline,
        phi_keys=phi_keys,
        registry=registry,
        preserve_record_id=preserve_record_id,
        variable_labels=variable_labels,
        variable_labels_by_form=variable_labels_by_form,
        variable_label_index=variable_label_index,
        _spec_override=spec_override,
    )
    counters = seq_counters if seq_counters is not None else {}

    grouped: dict[str, list[_PreparedSdtmRow]] = {}
    for idx, rec in enumerate(records_seq):
        prepared = normalizer.prepare_record(rec, idx)
        if prepared is not None:
            grouped.setdefault(prepared.usubjid or "", []).append(prepared)

    rows: list[dict[str, Any]] = []
    for usubjid in sorted(grouped):
        rows.extend(
            normalizer.finalize_subject_group(
                grouped[usubjid],
                counters,
                record_seqs=record_seqs,
                seq_overrides=seq_overrides,
                lineage_out=lineage_out,
            )
        )
    if normalizer.domain_clean == "DM":
        return deduplicate_sdtm_rows(rows)
    return rows


def transform_records_to_sdtm(
    records: Iterable[Any],
    domain: str,
    study_key: str,
    *,
    include_deleted: bool = False,
    mask_phi: bool = True,
    seq_counters: dict[str, int] | None = None,
    record_seqs: dict[str, int] | None = None,
    preserve_record_id: bool = False,
    seq_overrides: Mapping[str, int] | None = None,
    lineage_out: dict[str, dict[str, Any]] | None = None,
    phi_keys: Iterable[str] | None = None,
    registry: SensitivityRegistry | None = None,
    pipeline: Any = _UNSET_PIPELINE,
    enrichment_pipeline: Any = _UNSET_PIPELINE,
    variable_labels: Mapping[str, str] | None = None,
    variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    variable_label_index: VariableLabelIndex | None = None,
) -> pd.DataFrame:
    """Transform clinical records into a normalized CDISC SDTM domain DataFrame.

    Maps subject keys to USUBJID, study keys to STUDYID, sorts records per
    subject by canonical ``--DTC`` timestamp, domain topic variable, and record
    identifier, sequences records per subject (omitting ``DMSEQ`` on ``DM``),
    enforces PHI redaction (including optional form-scoped or study-wide
    ``variable_labels``) and ``StudyConfiguration`` rules, and converts event
    timestamps to standard ISO 8601 DTC string formats.
    """
    if pd is None:
        raise ImportError(
            "pandas is required for SDTM transformations. Install with "
            "'pip install \"imednet[export]\"'."
        )

    records_seq: Iterable[Any] = records
    spec_override: Mapping[str, Any] | None = None
    if isinstance(domain, str) and domain.strip().upper() == "DD":
        materialized = records if isinstance(records, Sequence) else list(records)
        records_seq = materialized
        spec_override = _resolve_dd_legacy_spec_if_needed(
            domain,
            materialized,
            include_deleted=include_deleted,
        )

    resolved_pipeline = _resolve_sdtm_pipeline(study_key, pipeline, enrichment_pipeline)
    normalizer = _SdtmNormalizer(
        domain=domain,
        study_key=study_key,
        include_deleted=include_deleted,
        mask_phi=mask_phi,
        pipeline=resolved_pipeline,
        phi_keys=phi_keys,
        registry=registry,
        preserve_record_id=preserve_record_id,
        variable_labels=variable_labels,
        variable_labels_by_form=variable_labels_by_form,
        variable_label_index=variable_label_index,
        _spec_override=spec_override,
    )
    counters = seq_counters if seq_counters is not None else {}

    grouped: dict[str, list[_PreparedSdtmRow]] = {}
    for idx, rec in enumerate(records_seq):
        prepared = normalizer.prepare_record(rec, idx)
        if prepared is not None:
            grouped.setdefault(prepared.usubjid or "", []).append(prepared)

    rows: list[dict[str, Any]] = []
    for usubjid in sorted(grouped):
        rows.extend(
            normalizer.finalize_subject_group(
                grouped[usubjid],
                counters,
                record_seqs=record_seqs,
                seq_overrides=seq_overrides,
                lineage_out=lineage_out,
            )
        )
    if normalizer.domain_clean == "DM":
        rows = deduplicate_sdtm_rows(rows)

    return normalizer.rows_to_dataframe(rows)


__all__ = [
    "SDTM_DOMAIN_SPECS",
    "VALID_NAMING_CONVENTIONS",
    "_SDTM_RECORDS_SORT",
    "_UNSET_PIPELINE",
    "VariableLabelIndex",
    "_SdtmNormalizer",
    "_collapse_alnum_key",
    "_extract_stream_usubjid_and_id",
    "_iter_sorted_sdtm_frames",
    "async_iter_subject_ordered_sdtm_records",
    "build_form_sdtm_domain_map",
    "classify_dd_domain_fields",
    "coalesce_sdtm_dm_row",
    "deduplicate_sdtm_rows",
    "extract_record_form_ref",
    "extract_sdtm_composite_key",
    "filter_forms_by_sdtm_domain",
    "format_iso8601_dtc",
    "format_nested_variable_name",
    "format_variable_name",
    "get_sdtm_domain_variables",
    "is_variable_key_sensitive",
    "iter_subject_ordered_sdtm_records",
    "merge_form_ids_into_record_filter",
    "normalize_naming_convention",
    "prefix_colliding_variable_name",
    "record_matches_sdtm_domain",
    "resolve_form_sdtm_domain",
    "resolve_sdtm_domain",
    "transform_records_to_sdtm",
    "transform_records_to_sdtm_rows",
    "validate_sdtm_domain",
]
