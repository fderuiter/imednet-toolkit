"""Builders, PHI redactors, and schema validators for CDISC ODM 1.3.2 and Dataset-JSON v1.1."""

from __future__ import annotations

import copy
import json
import math
import re
import threading
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from functools import lru_cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

from imednet.models.sdtm import (
    _UNSET_PIPELINE,
    VariableLabelIndex,
    build_form_sdtm_domain_map,
    deduplicate_sdtm_rows,
    format_iso8601_dtc,
    format_nested_variable_name,
    get_sdtm_domain_variables,
    prefix_colliding_variable_name,
    resolve_form_sdtm_domain,
    transform_records_to_sdtm_rows,
)
from imednet.models.standards import (
    format_variable_name,
    normalize_naming_convention,
    resolve_sdtm_domain,
)
from imednet.utils.dates import normalize_iso_date
from imednet.utils.security import (
    SensitivityRegistry,
    build_study_sensitivity_registry,
    global_sensitivity_registry,
    mask_clinical_phi,
)
from imednet.utils.tabular import MASKED_SENTINEL

from .emit import (
    ODM_NS,
    _allocate_item_oids,
    _attr_or_key,
    _collect_cdisc_identifier_phi_keys,
    _is_cdisc_identifier_sensitive,
    _is_truthy_identifier_flag,
    _scrub_clinical_free_text,
)
from .exchange import (
    DatasetJsonBundle,
    DatasetJsonColumn,
    DatasetJsonEnvelope,
    DatasetJsonItemType,
    DatasetJsonScalar,
    DatasetJsonSourceSystem,
    DatasetJsonTargetDataType,
    OdmAdminData,
    OdmAnnotation,
    OdmArchive,
    OdmAuditRecord,
    OdmClinicalData,
    OdmFlag,
    OdmFormData,
    OdmItemData,
    OdmItemGroupData,
    OdmLocation,
    OdmMetaDataVersion,
    OdmMetaDataVersionRef,
    OdmReferenceData,
    OdmSignature,
    OdmSignatureDef,
    OdmStudyEventData,
    OdmSubjectData,
    OdmUser,
)
from .models import Choice, DataDictionary, Form, Metadata, Variable
from .normalize import _is_file_target, _safe_is_file, normalize_variable_type
from .schema import _parse_json_validation_source

ODM_132_XSD_PATH = Path(__file__).parent / "resources" / "cdisc-odm-1.3.2.xsd"
_ODM_XSD_SCHEMA_LOCK = threading.Lock()
_ODM_XSD_SCHEMA_CACHE: dict[str, tuple[Any, threading.Lock]] = {}
DATASET_JSON_110_SCHEMA_PATH = (
    Path(__file__).parent / "resources" / "dataset-json-1.1.0.schema.json"
)
UNSCHEDULED_EVENT_OID = "SE.UNSCHEDULED"
DEFAULT_EPOCH_DATETIME = "1970-01-01T00:00:00Z"

_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_NCNAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SDTM_BIRTH_DATE_TOKENS = frozenset(
    {"brthdtc", "brthdat", "birthdate", "dob", "dateofbirth", "birthdt"}
)


def make_oid_slug(raw: Any, fallback: str = "UNKNOWN") -> str:
    """Normalize an arbitrary token into a deterministic CDISC OID segment."""
    if raw is None:
        return fallback
    cleaned = _SLUG_RE.sub("_", str(raw).strip()).strip("_.")
    return cleaned or fallback


def make_xml_ncname(
    prefix: str,
    *parts: Any,
    used_ids: set[str] | None = None,
) -> str:
    """Construct a valid XML ``xs:ID`` NCName token starting with an ASCII letter."""
    joined = "_".join(
        _NCNAME_CLEAN_RE.sub("_", str(p).strip()).strip("_.")
        for p in parts
        if p is not None and str(p).strip()
    )
    token = f"{prefix}_{joined}" if joined else prefix
    if not token[0].isalpha() and token[0] != "_":
        token = f"ID_{token}"
    if used_ids is not None:
        if token in used_ids:
            suffix = 2
            while f"{token}_{suffix}" in used_ids:
                suffix += 1
            token = f"{token}_{suffix}"
        used_ids.add(token)
    return token


def make_user_oid(user_token: Any) -> str:
    """Return a deterministic ODM ``UserOID`` for *user_token*."""
    slug = make_oid_slug(user_token, fallback="SYSTEM")
    return slug if slug.startswith("USR.") else f"USR.{slug}"


def make_location_oid(site_token: Any) -> str:
    """Return a deterministic ODM ``LocationOID`` for *site_token*."""
    slug = make_oid_slug(site_token, fallback="DEFAULT_SITE")
    return slug if slug.startswith("LOC.") else f"LOC.{slug}"


def make_study_event_oid(visit_token: Any) -> str:
    """Return a deterministic ODM ``StudyEventOID`` for *visit_token*."""
    if visit_token is None or str(visit_token).strip() in {"", "0", "-1"}:
        return UNSCHEDULED_EVENT_OID
    raw_str = str(visit_token).strip()
    if raw_str.startswith("SE."):
        return raw_str
    return f"SE.{make_oid_slug(raw_str, fallback='VISIT')}"


_MDY_OR_YMD_DT_RE = re.compile(
    r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})[T ]"
    r"(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}:?\d{2})?$"
)
_YMD_SLASH_DT_RE = re.compile(
    r"^(\d{4})/(\d{1,2})/(\d{1,2})[T ]"
    r"(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}:?\d{2})?$"
)
_ISO_DT_CANDIDATE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}:?\d{2})?$"
)
_DATASET_JSON_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
)
_DATASET_JSON_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATASET_JSON_ISO_TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$")
_DATASET_JSON_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_SHORT_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2})(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
_VALID_DATASET_JSON_DATA_TYPES: frozenset[str] = frozenset(
    {
        "string",
        "integer",
        "float",
        "double",
        "decimal",
        "boolean",
        "date",
        "time",
        "datetime",
        "URI",
    }
)


def _normalize_tz_suffix(tz_raw: str | None) -> str:
    if not tz_raw or tz_raw == "Z":
        return "Z"
    if len(tz_raw) == 5 and ":" not in tz_raw:
        return f"{tz_raw[:3]}:{tz_raw[3:]}"
    return tz_raw


def _pad_hms(hms_raw: str) -> str:
    parts = hms_raw.split(":", 1)
    if len(parts[0]) == 1:
        return f"0{parts[0]}:{parts[1]}"
    return hms_raw


def _parse_utc_odm_datetime(
    value: Any,
    *,
    date_order: Literal["MDY", "DMY"] = "MDY",
) -> str | None:
    """Parse *value* into a canonical UTC ``YYYY-MM-DDTHH:MM:SSZ`` string or return ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt_utc = value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return f"{value.isoformat()}T00:00:00Z"
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None

    m_iso = _ISO_DT_CANDIDATE_RE.fullmatch(raw)
    if m_iso:
        iso_str = (
            f"{m_iso.group(1)}T{_pad_hms(m_iso.group(2))}{_normalize_tz_suffix(m_iso.group(3))}"
        )
        try:
            parsed = datetime.fromisoformat(iso_str)
            dt_utc = (
                parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
            )
            return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None

    m_mdy_dt = _MDY_OR_YMD_DT_RE.fullmatch(raw)
    if m_mdy_dt:
        first_s, second_s, yr_s, hms_s, tz_s = m_mdy_dt.groups()
        mo_s, day_s = (second_s, first_s) if date_order == "DMY" else (first_s, second_s)
        try:
            cal_d = date(int(yr_s), int(mo_s), int(day_s))
            iso_str = f"{cal_d.isoformat()}T{_pad_hms(hms_s)}{_normalize_tz_suffix(tz_s)}"
            parsed = datetime.fromisoformat(iso_str)
            dt_utc = (
                parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
            )
            return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None

    m_ymd_slash = _YMD_SLASH_DT_RE.fullmatch(raw)
    if m_ymd_slash:
        yr_s, mo_s, day_s, hms_s, tz_s = m_ymd_slash.groups()
        try:
            cal_d = date(int(yr_s), int(mo_s), int(day_s))
            iso_str = f"{cal_d.isoformat()}T{_pad_hms(hms_s)}{_normalize_tz_suffix(tz_s)}"
            parsed = datetime.fromisoformat(iso_str)
            dt_utc = (
                parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
            )
            return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None

    if re.fullmatch(r"\d{1,2}-\d{1,2}-\d{4}", raw):
        first_i, second_i, yr_i = (int(part) for part in raw.split("-"))
        mo_i, day_i = (second_i, first_i) if date_order == "DMY" else (first_i, second_i)
        try:
            cal_d = date(yr_i, mo_i, day_i)
            return f"{cal_d.isoformat()}T00:00:00Z"
        except ValueError:
            return None

    norm_date = normalize_iso_date(raw, date_order=date_order)
    if isinstance(norm_date, str) and _DATASET_JSON_ISO_DATE_RE.fullmatch(norm_date):
        try:
            date.fromisoformat(norm_date)
            return f"{norm_date}T00:00:00Z"
        except ValueError:
            return None

    return None


def normalize_odm_datetime(
    value: Any,
    *,
    fallback: str = DEFAULT_EPOCH_DATETIME,
    strict: bool = False,
) -> str:
    """Format temporal scalars or EDC date strings into deterministic UTC ISO-8601 timestamps."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if strict:
            raise ValueError(
                f"Invalid explicit creation_datetime {value!r}; expected non-empty ISO-8601 datetime "
                "(fails xs:dateTime XSD validation)"
            )
        return fallback
    parsed_utc = _parse_utc_odm_datetime(value)
    if parsed_utc is not None:
        return parsed_utc
    if strict:
        raise ValueError(
            f"Invalid explicit creation_datetime {value!r}; expected ISO-8601 or MM-DD-YYYY datetime "
            "(fails xs:dateTime XSD validation)"
        )
    raw = str(value).strip()
    return raw.replace(" ", "T") if " " in raw and "T" not in raw else raw


def _collect_max_snapshot_datetime(candidates: Iterable[Any]) -> str:
    """Select the maximum normalized ISO-8601 timestamp across *candidates* deterministically."""
    valid_stamps: list[str] = []
    for cand in candidates:
        if cand is None or (isinstance(cand, str) and not cand.strip()):
            continue
        norm = normalize_odm_datetime(cand, fallback="")
        if norm and norm != DEFAULT_EPOCH_DATETIME and re.match(r"^\d{4}-\d{2}-\d{2}T", norm):
            valid_stamps.append(norm)
    return max(valid_stamps) if valid_stamps else DEFAULT_EPOCH_DATETIME


def _is_birth_variable(key: str) -> bool:
    cleaned = re.sub(r"[^a-z0-9]", "", key.lower())
    return bool(cleaned) and (cleaned in _SDTM_BIRTH_DATE_TOKENS or cleaned.endswith("brthdtc"))


def _resolve_toolkit_version() -> str:
    """Resolve the installed ``imednet`` package version with a deterministic fallback."""
    try:
        return _pkg_version("imednet")
    except PackageNotFoundError:
        return "0.1.0"


def _mask_scalar_if_sensitive(
    value: Any,
    *,
    var_name: str,
    item_oid: str | None = None,
    label: str | None = None,
    mask_phi: bool = True,
    registry: SensitivityRegistry | None = None,
    as_sdtm: bool = False,
    is_birth_sdtm: bool | None = None,
    is_sensitive: bool | None = None,
) -> Any:
    """Apply ``SensitivityRegistry`` masking to a clinical variable value when ``mask_phi=True``."""
    if not mask_phi or value is None:
        return value
    active_reg = global_sensitivity_registry if registry is None else registry
    if as_sdtm:
        birth_flag = (
            (_is_birth_variable(var_name) and not active_reg.is_exempt(var_name))
            if is_birth_sdtm is None
            else is_birth_sdtm
        )
        if birth_flag:
            return format_iso8601_dtc(value, mask_phi=True)
    sens_flag = (
        _is_cdisc_identifier_sensitive(active_reg, var_name, item_oid, label=label)
        if is_sensitive is None
        else is_sensitive
    )
    if sens_flag:
        return MASKED_SENTINEL
    if isinstance(value, (dict, list, tuple)):
        return mask_clinical_phi(value, registry=active_reg)
    return value


def build_datadict_from_sdk_metadata(
    study_key: str,
    *,
    forms: Sequence[Any] = (),
    variables: Sequence[Any] = (),
    intervals: Sequence[Any] = (),
    study_name: str | None = None,
    study_description: str | None = None,
    protocol_name: str | None = None,
) -> DataDictionary:
    """Construct a canonical :class:`DataDictionary` from SDK Form/Variable/Interval objects."""
    vars_by_form_key: dict[str, list[Variable]] = {}
    vars_by_form_id: dict[int, list[Variable]] = {}

    for raw_var in variables:
        v_name = str(_attr_or_key(raw_var, "variable_name", "variableName", "name") or "").strip()
        if not v_name:
            continue
        v_type = _attr_or_key(raw_var, "variable_type", "variableType")
        v_label = _attr_or_key(raw_var, "label", "description")
        v_seq = _attr_or_key(raw_var, "sequence", "order")
        v_req = _attr_or_key(raw_var, "required")
        raw_choices = _attr_or_key(raw_var, "choices") or ()
        choices_list: list[Choice] = []
        if isinstance(raw_choices, Sequence) and not isinstance(raw_choices, (str, bytes)):
            for idx, ch in enumerate(raw_choices, 1):
                c_val = _attr_or_key(ch, "choice_value", "choiceValue", "value")
                c_txt = _attr_or_key(ch, "choice_text", "choiceText", "label", "text")
                if c_val is not None:
                    choices_list.append(
                        Choice(
                            choiceValue=str(c_val),
                            choiceText=str(c_txt if c_txt is not None else c_val),
                            position=_attr_or_key(ch, "position") or idx,
                        )
                    )
        raw_extra = _attr_or_key(raw_var, "extraAttributes", "extra_attributes")
        ident_flag = _attr_or_key(raw_var, "identifier")
        if ident_flag is None and isinstance(raw_extra, Mapping):
            ident_flag = raw_extra.get("identifier")
        extra_attrs: dict[str, Any] = {}
        if _is_truthy_identifier_flag(ident_flag):
            extra_attrs["identifier"] = ident_flag
        var_model = Variable(
            variableName=v_name,
            variableType=normalize_variable_type(str(v_type) if v_type is not None else None)
            or "Text",
            label=str(v_label) if v_label is not None else v_name,
            sequence=int(v_seq) if isinstance(v_seq, int) and not isinstance(v_seq, bool) else None,
            required="Yes" if v_req in (True, "Yes", "yes", "true", "1") else "No",
            choices=choices_list,
            extraAttributes=extra_attrs,
        )
        fk = _attr_or_key(raw_var, "form_key", "formKey")
        fid = _attr_or_key(raw_var, "form_id", "formId")
        if fk:
            vars_by_form_key.setdefault(str(fk), []).append(var_model)
        elif isinstance(fid, int) and not isinstance(fid, bool):
            vars_by_form_id.setdefault(fid, []).append(var_model)

    dd_forms: list[Form] = []
    seen_form_keys: set[str] = set()
    for raw_form in forms:
        fk_raw = _attr_or_key(raw_form, "form_key", "formKey")
        fid_raw = _attr_or_key(raw_form, "form_id", "formId")
        fk_str = str(fk_raw).strip() if fk_raw else (f"FORM_{fid_raw}" if fid_raw else "")
        if not fk_str or fk_str in seen_form_keys:
            continue
        seen_form_keys.add(fk_str)
        f_vars = list(vars_by_form_key.get(fk_str, []))
        if not f_vars and isinstance(fid_raw, int) and not isinstance(fid_raw, bool):
            f_vars = list(vars_by_form_id.get(fid_raw, []))
        f_name = _attr_or_key(raw_form, "form_name", "formName")
        f_type = _attr_or_key(raw_form, "form_type", "formType")
        dd_forms.append(
            Form(
                formId=fid_raw if isinstance(fid_raw, (int, str)) else None,
                formKey=fk_str,
                formName=str(f_name) if f_name else fk_str,
                formType=str(f_type) if f_type else None,
                extraAttributes={"repeating": "Yes"},
                variables=f_vars,
            )
        )

    for fk_str, orphan_vars in sorted(vars_by_form_key.items()):
        if fk_str not in seen_form_keys:
            seen_form_keys.add(fk_str)
            dd_forms.append(
                Form(
                    formKey=fk_str,
                    formName=fk_str,
                    extraAttributes={"repeating": "Yes"},
                    variables=orphan_vars,
                )
            )

    visits_meta: list[dict[str, Any]] = []
    proto_refs: list[dict[str, Any]] = []
    seen_visit_oids: set[str] = set()
    for idx, iv in enumerate(intervals, 1):
        iv_name = _attr_or_key(iv, "interval_name", "intervalName", "name")
        iv_id = _attr_or_key(iv, "interval_id", "intervalId")
        token = iv_name or iv_id
        if token is None:
            continue
        se_oid = make_study_event_oid(token)
        if se_oid in seen_visit_oids:
            continue
        seen_visit_oids.add(se_oid)
        iv_forms_raw = _attr_or_key(iv, "forms") or ()
        iv_form_refs: list[dict[str, Any]] = []
        for f_idx, f_summary in enumerate(iv_forms_raw, 1):
            sf_key = _attr_or_key(f_summary, "form_key", "formKey")
            if sf_key and str(sf_key) in seen_form_keys:
                iv_form_refs.append(
                    {"formOid": str(sf_key), "orderNumber": f_idx, "mandatory": "No"}
                )
        visits_meta.append(
            {
                "oid": se_oid,
                "name": str(iv_name or se_oid),
                "repeating": "Yes",
                "type": "Scheduled",
                "forms": iv_form_refs,
            }
        )
        proto_refs.append(
            {
                "studyEventOid": se_oid,
                "orderNumber": idx,
                "mandatory": "No",
            }
        )

    extra_meta: dict[str, Any] = {
        "studyName": study_name or study_key,
        "studyDescription": study_description or f"Clinical Archive for {study_key}",
        "protocolName": protocol_name or study_key,
    }
    if visits_meta:
        extra_meta["visits"] = visits_meta
        extra_meta["protocol"] = {"studyEventRefs": proto_refs}

    return DataDictionary(
        metadata=Metadata(studyKey=study_key, source="imednet_sdk", extraAttributes=extra_meta),
        forms=dd_forms,
    )


def map_sites_and_users_to_admin_data(
    study_key: str,
    *,
    sites: Iterable[Any] = (),
    users: Iterable[Any] = (),
    inferred_site_tokens: Iterable[tuple[Any, str | None]] = (),
    inferred_user_tokens: Iterable[Any] = (),
    metadata_version_oid: str = "MDV.001",
    effective_date: str = "1970-01-01",
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
) -> OdmAdminData:
    """Map iMednet ``Site`` and ``User`` metadata into a deterministic ``OdmAdminData`` model."""
    reg = build_study_sensitivity_registry(custom_phi_keys)
    locations_by_oid: dict[str, OdmLocation] = {}
    site_id_to_oid: dict[str, str] = {}

    for site in sites:
        site_id = _attr_or_key(site, "site_id", "siteId")
        site_name = _attr_or_key(site, "site_name", "siteName", "name")
        token = site_id if site_id is not None else site_name
        if token is None:
            continue
        loc_oid = make_location_oid(token)
        eff_raw = _attr_or_key(site, "date_created", "dateCreated")
        eff_date = (
            normalize_odm_datetime(eff_raw, fallback=f"{effective_date}T00:00:00Z")[:10]
            if eff_raw
            else effective_date
        )
        loc_name = str(site_name) if site_name else str(token)
        locations_by_oid[loc_oid] = OdmLocation(
            oid=loc_oid,
            name=loc_name,
            locationType="Site",
            metaDataVersionRefs=(
                OdmMetaDataVersionRef(
                    studyOID=study_key,
                    metaDataVersionOID=metadata_version_oid,
                    effectiveDate=eff_date,
                ),
            ),
        )
        if site_id is not None:
            site_id_to_oid[str(site_id)] = loc_oid
        if site_name:
            site_id_to_oid[str(site_name)] = loc_oid

    for site_tok, site_label in inferred_site_tokens:
        if site_tok is None and not site_label:
            continue
        lookup_key = str(site_tok) if site_tok is not None else str(site_label)
        if lookup_key in site_id_to_oid:
            continue
        loc_oid = make_location_oid(site_tok if site_tok is not None else site_label)
        if loc_oid not in locations_by_oid:
            locations_by_oid[loc_oid] = OdmLocation(
                oid=loc_oid,
                name=str(site_label or site_tok),
                locationType="Site",
                metaDataVersionRefs=(
                    OdmMetaDataVersionRef(
                        studyOID=study_key,
                        metaDataVersionOID=metadata_version_oid,
                        effectiveDate=effective_date,
                    ),
                ),
            )
        site_id_to_oid[lookup_key] = loc_oid

    if not locations_by_oid:
        default_loc_oid = make_location_oid("DEFAULT_SITE")
        locations_by_oid[default_loc_oid] = OdmLocation(
            oid=default_loc_oid,
            name="Default Study Site",
            locationType="Site",
            metaDataVersionRefs=(
                OdmMetaDataVersionRef(
                    studyOID=study_key,
                    metaDataVersionOID=metadata_version_oid,
                    effectiveDate=effective_date,
                ),
            ),
        )

    users_by_oid: dict[str, OdmUser] = {}
    for user in users:
        login = _attr_or_key(user, "user_name", "userName", "login_name", "loginName", "login")
        uid = _attr_or_key(user, "user_id", "userId")
        token = login or uid
        if token is None:
            continue
        u_oid = make_user_oid(token)
        first_name = _attr_or_key(user, "first_name", "firstName")
        last_name = _attr_or_key(user, "last_name", "lastName")
        email_raw = _attr_or_key(user, "email")
        email_val: str | None = None
        if email_raw is not None and str(email_raw).strip():
            email_val = (
                MASKED_SENTINEL
                if (mask_phi and reg.is_sensitive("email"))
                else str(email_raw).strip()
            )
        full_parts = [str(p).strip() for p in (first_name, last_name) if p and str(p).strip()]
        full_name = " ".join(full_parts) if full_parts else None
        roles = _attr_or_key(user, "roles") or ()
        user_type = "Investigator"
        loc_refs: list[str] = []
        if isinstance(roles, Sequence) and not isinstance(roles, (str, bytes)):
            for role in roles:
                r_name = str(_attr_or_key(role, "name", "role_id", "roleId") or "").lower()
                if "monitor" in r_name or "sponsor" in r_name or "data" in r_name:
                    user_type = "Sponsor"
                r_sites = _attr_or_key(role, "sites") or ()
                if isinstance(r_sites, Sequence) and not isinstance(r_sites, (str, bytes)):
                    for rs in r_sites:
                        cand_oid = site_id_to_oid.get(str(rs)) or make_location_oid(rs)
                        if cand_oid in locations_by_oid and cand_oid not in loc_refs:
                            loc_refs.append(cand_oid)
        users_by_oid[u_oid] = OdmUser(
            oid=u_oid,
            userType=user_type,
            loginName=str(login) if login else str(token),
            displayName=full_name or (str(login) if login else str(token)),
            fullName=full_name,
            firstName=str(first_name) if first_name else None,
            lastName=str(last_name) if last_name else None,
            email=email_val,
            locationRefs=tuple(sorted(loc_refs)),
        )

    for u_tok in inferred_user_tokens:
        if u_tok is None or not str(u_tok).strip():
            continue
        u_oid = make_user_oid(u_tok)
        if u_oid not in users_by_oid:
            users_by_oid[u_oid] = OdmUser(
                oid=u_oid,
                userType="Other",
                loginName=str(u_tok).strip(),
                displayName=str(u_tok).strip(),
            )

    if not users_by_oid:
        sys_oid = make_user_oid("SYSTEM")
        users_by_oid[sys_oid] = OdmUser(
            oid=sys_oid,
            userType="Sponsor",
            loginName="SYSTEM",
            displayName="System Export User",
        )

    return OdmAdminData(
        studyOID=study_key,
        users=tuple(users_by_oid[k] for k in sorted(users_by_oid)),
        locations=tuple(locations_by_oid[k] for k in sorted(locations_by_oid)),
    )


def map_revisions_to_audit_records(
    revisions: Iterable[Any],
    *,
    default_location_oid: str | None = None,
    site_oid_by_record_id: Mapping[int, str] | None = None,
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    used_xml_ids: set[str] | None = None,
) -> tuple[dict[int, list[OdmAuditRecord]], list[OdmAuditRecord]]:
    """Map iMednet ``RecordRevision`` items into ODM ``<AuditRecord>`` objects.

    Returns ``(by_record_id, all_ordered_audit_records)``.
    """
    reg = build_study_sensitivity_registry(custom_phi_keys)
    fallback_loc = default_location_oid or make_location_oid("DEFAULT_SITE")
    active_xml_ids = used_xml_ids if used_xml_ids is not None else set()
    by_record: dict[int, list[tuple[int, int, OdmAuditRecord]]] = {}
    unkeyed: list[OdmAuditRecord] = []

    for idx, rev in enumerate(revisions, 1):
        rec_id_raw = _attr_or_key(rev, "record_id", "recordId")
        rec_id = (
            int(rec_id_raw)
            if isinstance(rec_id_raw, int) and not isinstance(rec_id_raw, bool)
            else None
        )
        rev_num_raw = _attr_or_key(rev, "record_revision", "recordRevision")
        rev_num = (
            int(rev_num_raw)
            if isinstance(rev_num_raw, int) and not isinstance(rev_num_raw, bool)
            else idx
        )
        rev_id_raw = _attr_or_key(rev, "record_revision_id", "recordRevisionId")
        user_raw = _attr_or_key(rev, "user", "role") or "SYSTEM"
        user_oid = make_user_oid(user_raw)

        site_raw = _attr_or_key(rev, "site_id", "siteId", "site_name", "siteName")
        if site_raw is not None:
            loc_oid = make_location_oid(site_raw)
        elif rec_id is not None and site_oid_by_record_id and rec_id in site_oid_by_record_id:
            loc_oid = site_oid_by_record_id[rec_id]
        else:
            loc_oid = fallback_loc

        ts_raw = _attr_or_key(rev, "date_created", "dateCreated")
        ts_str = normalize_odm_datetime(ts_raw)

        reason_raw = _attr_or_key(rev, "reason_for_change", "reasonForChange")
        reason_str: str | None = None
        if reason_raw is not None and str(reason_raw).strip():
            reason_str = (
                _scrub_clinical_free_text(str(reason_raw), registry=reg)
                if mask_phi
                else str(reason_raw)
            )
        else:
            status_raw = _attr_or_key(rev, "record_status", "recordStatus")
            if status_raw is not None and str(status_raw).strip():
                reason_str = f"Status: {status_raw}"

        ar_id = (
            make_xml_ncname("AR", rec_id, rev_num, used_ids=active_xml_ids)
            if rec_id is not None
            else make_xml_ncname("AR_REV", rev_id_raw or idx, used_ids=active_xml_ids)
        )
        source_id = (
            str(rev_id_raw)
            if rev_id_raw is not None
            else (f"{rec_id}:{rev_num}" if rec_id is not None else str(idx))
        )
        audit_rec = OdmAuditRecord(
            id=ar_id,
            editPoint="DBAudit",
            usedImputationMethod="No",
            userOID=user_oid,
            locationOID=loc_oid,
            dateTimeStamp=ts_str,
            reasonForChange=reason_str,
            sourceID=source_id,
        )
        if rec_id is not None:
            by_record.setdefault(rec_id, []).append((rev_num, idx, audit_rec))
        else:
            unkeyed.append(audit_rec)

    grouped: dict[int, list[OdmAuditRecord]] = {}
    all_ordered: list[OdmAuditRecord] = []
    for rid in sorted(by_record):
        ordered_chain = [item[2] for item in sorted(by_record[rid], key=lambda t: (t[0], t[1]))]
        grouped[rid] = ordered_chain
        all_ordered.extend(ordered_chain)
    all_ordered.extend(unkeyed)
    return grouped, all_ordered


def map_queries_to_annotations(
    queries: Iterable[Any],
    *,
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    used_xml_ids: set[str] | None = None,
    variable_labels: Mapping[str, str | None] | None = None,
    record_variable_labels: Mapping[tuple[int, str], str | None] | None = None,
    sensitive_record_variables: Collection[tuple[int, str]] | None = None,
) -> tuple[
    dict[tuple[int, str], list[OdmAnnotation]],
    dict[int, list[OdmAnnotation]],
    dict[str, list[OdmAnnotation]],
    list[OdmAnnotation],
]:
    """Map iMednet ``Query`` and ``QueryComment`` histories into ODM ``<Annotation>`` objects.

    Optional ``variable_labels`` (variable name -> label), ``record_variable_labels``
    (``(record_id, variable_name)`` -> form-scoped label), and ``sensitive_record_variables``
    (``(record_id, variable_name)`` pairs known to be PHI-sensitive) propagate variable
    label and inherited sensitivity into query comment masking.

    Returns ``(by_record_and_var, by_record_only, by_subject_only, unattached_annotations)``.
    """
    reg = build_study_sensitivity_registry(custom_phi_keys)
    active_xml_ids = used_xml_ids if used_xml_ids is not None else set()
    sensitive_rec_vars_set = (
        set(sensitive_record_variables) if sensitive_record_variables else set()
    )
    by_rec_var: dict[tuple[int, str], list[OdmAnnotation]] = {}
    by_rec: dict[int, list[OdmAnnotation]] = {}
    by_subj: dict[str, list[OdmAnnotation]] = {}
    unattached: list[OdmAnnotation] = []

    seq_counter = 0
    for q_idx, query in enumerate(queries, 1):
        ann_id_raw = _attr_or_key(query, "annotation_id", "annotationId") or q_idx
        ann_type_raw = _attr_or_key(query, "annotation_type", "annotationType")
        rec_id_raw = _attr_or_key(query, "record_id", "recordId")
        rec_id = (
            int(rec_id_raw)
            if isinstance(rec_id_raw, int) and not isinstance(rec_id_raw, bool)
            else None
        )
        var_raw = _attr_or_key(query, "variable")
        var_name = str(var_raw).strip() if var_raw is not None and str(var_raw).strip() else None
        var_label: str | None = None
        if var_name is not None:
            if (
                record_variable_labels is not None
                and rec_id is not None
                and (rec_id, var_name) in record_variable_labels
            ):
                var_label = record_variable_labels[(rec_id, var_name)]
            elif variable_labels is not None:
                var_label = variable_labels.get(var_name)
        var_is_sensitive = bool(
            mask_phi
            and var_name
            and (
                (rec_id is not None and (rec_id, var_name) in sensitive_rec_vars_set)
                or _is_cdisc_identifier_sensitive(reg, var_name, label=var_label)
            )
        )
        subj_raw = _attr_or_key(query, "subject_key", "subjectKey")
        subj_key = str(subj_raw).strip() if subj_raw is not None and str(subj_raw).strip() else None
        desc_raw = _attr_or_key(query, "description")
        q_status_raw = _attr_or_key(query, "status")
        q_status_str = (
            str(q_status_raw.value if hasattr(q_status_raw, "value") else q_status_raw).strip()
            if q_status_raw is not None and str(q_status_raw).strip()
            else None
        )

        comments_raw = _attr_or_key(query, "query_comments", "queryComments") or ()
        comments_list = (
            list(comments_raw)
            if isinstance(comments_raw, Sequence) and not isinstance(comments_raw, (str, bytes))
            else []
        )

        emitted_for_query: list[OdmAnnotation] = []
        if comments_list:
            sorted_comments = sorted(
                enumerate(comments_list, 1),
                key=lambda pair: (
                    _attr_or_key(pair[1], "sequence")
                    if isinstance(_attr_or_key(pair[1], "sequence"), int)
                    else pair[0]
                ),
            )
            for c_idx, comment_obj in sorted_comments:
                seq_counter += 1
                c_seq = _attr_or_key(comment_obj, "sequence") or c_idx
                c_text_raw = _attr_or_key(comment_obj, "comment")
                c_status = _attr_or_key(comment_obj, "annotation_status", "annotationStatus")
                c_closed = _attr_or_key(comment_obj, "closed")
                parts: list[str] = []
                if c_idx == 1 and desc_raw and str(desc_raw).strip():
                    parts.append(str(desc_raw).strip())
                if c_text_raw and str(c_text_raw).strip():
                    parts.append(str(c_text_raw).strip())
                raw_combined = " - ".join(parts) if parts else f"Query {ann_id_raw}"
                if var_is_sensitive:
                    comment_str = MASKED_SENTINEL
                elif mask_phi:
                    comment_str = _scrub_clinical_free_text(raw_combined, registry=reg)
                else:
                    comment_str = raw_combined
                sponsor_or_site = (
                    "Site" if ann_type_raw and "site" in str(ann_type_raw).lower() else "Sponsor"
                )
                status_token = (
                    str(c_status).strip()
                    if c_status and str(c_status).strip()
                    else (
                        q_status_str if q_status_str else ("Closed" if c_closed is True else "Open")
                    )
                )
                flags = [
                    OdmFlag(
                        flagValue=status_token,
                        flagValueCodeListOID="CL.IMEDNET_QUERY_STATUS",
                        flagType=str(ann_type_raw).strip() if ann_type_raw else None,
                        flagTypeCodeListOID=("CL.IMEDNET_QUERY_TYPE" if ann_type_raw else None),
                    )
                ]
                emitted_for_query.append(
                    OdmAnnotation(
                        seqNum=seq_counter,
                        id=make_xml_ncname("ANN", ann_id_raw, c_seq, used_ids=active_xml_ids),
                        comment=comment_str,
                        sponsorOrSite=sponsor_or_site,
                        flags=tuple(flags),
                    )
                )
        else:
            seq_counter += 1
            raw_desc = (
                str(desc_raw).strip()
                if desc_raw and str(desc_raw).strip()
                else f"Query {ann_id_raw}"
            )
            if var_is_sensitive:
                comment_str = MASKED_SENTINEL
            elif mask_phi:
                comment_str = _scrub_clinical_free_text(raw_desc, registry=reg)
            else:
                comment_str = raw_desc
            flags = [
                OdmFlag(
                    flagValue=q_status_str or "Open",
                    flagValueCodeListOID="CL.IMEDNET_QUERY_STATUS",
                    flagType=str(ann_type_raw).strip() if ann_type_raw else None,
                    flagTypeCodeListOID="CL.IMEDNET_QUERY_TYPE" if ann_type_raw else None,
                )
            ]
            emitted_for_query.append(
                OdmAnnotation(
                    seqNum=seq_counter,
                    id=make_xml_ncname("ANN", ann_id_raw, 1, used_ids=active_xml_ids),
                    comment=comment_str,
                    sponsorOrSite="Sponsor",
                    flags=tuple(flags),
                )
            )

        if rec_id is not None and var_name is not None:
            by_rec_var.setdefault((rec_id, var_name), []).extend(emitted_for_query)
        elif rec_id is not None:
            by_rec.setdefault(rec_id, []).extend(emitted_for_query)
        elif subj_key is not None:
            by_subj.setdefault(subj_key, []).extend(emitted_for_query)
        else:
            unattached.extend(emitted_for_query)

    return by_rec_var, by_rec, by_subj, unattached


def _format_odm_item_value(val: Any) -> tuple[str | None, bool]:
    """Convert a Python scalar into an ODM ``<ItemData>`` ``(Value, IsNull)`` pair."""
    if val is None:
        return None, True
    if isinstance(val, bool):
        return ("true" if val else "false"), False
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None, True
    if isinstance(val, datetime):
        return normalize_odm_datetime(val), False
    if isinstance(val, date):
        return val.isoformat(), False
    if isinstance(val, (dict, list, tuple)):
        return json.dumps(val, sort_keys=True, ensure_ascii=False, default=str), False
    text = str(val)
    if text == "":
        return None, True
    return text, False


def _run_enrichment_record_map(
    enrichment_pipeline: Any,
    rdata: dict[str, Any],
    *,
    mask_phi: bool,
    form_key: str | None = None,
) -> dict[str, Any]:
    """Run an enrichment pipeline on a single record payload dict with graceful signature fallback."""
    if enrichment_pipeline is None or not callable(getattr(enrichment_pipeline, "process", None)):
        return rdata
    try:
        processed = enrichment_pipeline.process(rdata, mask_phi=mask_phi, form_key=form_key)
    except TypeError:
        try:
            processed = enrichment_pipeline.process(rdata, mask_phi=mask_phi)
        except TypeError:
            processed = enrichment_pipeline.process(rdata)
    return dict(processed) if isinstance(processed, Mapping) else rdata


def _collect_renamed_variable_pairs(
    enrichment_pipeline: Any,
    *,
    form_key: str | None = None,
    domain: str | None = None,
) -> dict[str, str]:
    """Return ``{source_var: target_field}`` pairs from *enrichment_pipeline* applicable to *form_key*."""
    if enrichment_pipeline is None:
        return {}
    raw_rules = getattr(enrichment_pipeline, "all_mappings", None)
    if not isinstance(raw_rules, Sequence):
        raw_map = getattr(enrichment_pipeline, "mappings", None)
        raw_rules = list(raw_map.values()) if isinstance(raw_map, Mapping) else []
    norm_fk = re.sub(r"[^a-z0-9]", "", (form_key or "").lower())
    norm_dom = resolve_sdtm_domain(domain, fallback="") if domain else ""
    renamed: dict[str, str] = {}
    for rule in raw_rules:
        if norm_dom:
            rule_dom = resolve_sdtm_domain(getattr(rule, "domain", None), fallback="")
            if rule_dom and rule_dom != norm_dom:
                continue
        src = getattr(rule, "source_variable_name", None)
        tgt = getattr(rule, "target_field", None)
        if not src or not tgt or str(src) == str(tgt):
            continue
        rule_fk = getattr(rule, "source_form_key", None)
        if rule_fk and norm_fk and re.sub(r"[^a-z0-9]", "", str(rule_fk).lower()) != norm_fk:
            continue
        renamed[str(src)] = str(tgt)
    return renamed


def _extract_optional_int(val: Any) -> int | None:
    """Extract an integer identifier, rejecting booleans and parsing digit strings."""
    if isinstance(val, int) and not isinstance(val, bool):
        return int(val)
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _extract_clean_str(val: Any) -> str | None:
    """Return a non-empty stripped string token, rejecting booleans."""
    if val is None or isinstance(val, bool):
        return None
    cleaned = str(val).strip()
    return cleaned or None


def _resolve_odm_subject_key(obj: Any) -> str | None:
    """Extract a normalized subject key from a record, subject, revision, or query."""
    return _extract_clean_str(
        _attr_or_key(obj, "subject_key", "subjectKey", "subject_id", "subjectId")
    )


def _filter_datadict_by_whitelists(
    dd: DataDictionary,
    *,
    allowed_form_ids: set[int] | None,
    allowed_var_names: set[str] | None,
    form_key_to_id: Mapping[str, int],
) -> DataDictionary:
    """Return a copy of *dd* scoped to *allowed_form_ids* and *allowed_var_names*."""
    scoped_forms: list[Form] = []
    for f_obj in dd.forms:
        if allowed_form_ids is not None:
            fid = _extract_optional_int(f_obj.formId)
            if fid is None:
                fid = form_key_to_id.get(f_obj.formKey)
            if fid not in allowed_form_ids:
                continue
        if allowed_var_names is not None:
            filtered_vars = [v for v in f_obj.variables if v.variableName in allowed_var_names]
            updates: dict[str, Any] = {"variables": filtered_vars}
            if f_obj.itemGroups:
                filtered_igs = [
                    ig.model_copy(
                        update={
                            "variables": [
                                v for v in ig.variables if v.variableName in allowed_var_names
                            ]
                        }
                    )
                    for ig in f_obj.itemGroups
                ]
                updates["itemGroups"] = filtered_igs
            scoped_forms.append(f_obj.model_copy(update=updates))
        else:
            scoped_forms.append(f_obj)

    surviving_form_keys = {f.formKey for f in scoped_forms}
    dd_updates: dict[str, Any] = {"forms": scoped_forms}
    raw_visits = dd.metadata.extraAttributes.get("visits")
    if isinstance(raw_visits, list):
        pruned_visits: list[Any] = []
        visits_changed = False
        for visit in raw_visits:
            if isinstance(visit, Mapping) and isinstance(visit.get("forms"), list):
                orig_forms = visit["forms"]
                kept_refs = [
                    vf
                    for vf in orig_forms
                    if not isinstance(vf, Mapping)
                    or str(vf.get("formOid") or "").strip() in surviving_form_keys
                ]
                if len(kept_refs) != len(orig_forms):
                    visits_changed = True
                    v_copy = dict(visit)
                    v_copy["forms"] = kept_refs
                    pruned_visits.append(v_copy)
                else:
                    pruned_visits.append(visit)
            else:
                pruned_visits.append(visit)
        if visits_changed:
            new_extra = dict(dd.metadata.extraAttributes)
            new_extra["visits"] = pruned_visits
            dd_updates["metadata"] = dd.metadata.model_copy(update={"extraAttributes": new_extra})

    return dd.model_copy(update=dd_updates)


def _prune_odm_queries_by_scope(
    queries: Sequence[Any],
    *,
    in_scope_record_ids: set[int],
    in_scope_subject_keys: set[str],
    allowed_var_names: set[str] | None,
) -> list[Any]:
    """Prune queries targeting out-of-scope records, subjects, or variables."""
    pruned: list[Any] = []
    for query in queries:
        rec_id = _extract_optional_int(_attr_or_key(query, "record_id", "recordId"))
        var_name = _extract_clean_str(_attr_or_key(query, "variable"))
        subj_key = _extract_clean_str(_attr_or_key(query, "subject_key", "subjectKey"))
        if (
            var_name is not None
            and allowed_var_names is not None
            and var_name not in allowed_var_names
        ):
            continue
        if rec_id is not None:
            if rec_id not in in_scope_record_ids:
                continue
            pruned.append(query)
        elif subj_key is not None:
            if subj_key not in in_scope_subject_keys:
                continue
            pruned.append(query)
    return pruned


def build_odm_archive(
    study_key: str,
    *,
    study: Any = None,
    data_dictionary: DataDictionary | None = None,
    forms: Sequence[Any] = (),
    variables: Sequence[Any] = (),
    intervals: Sequence[Any] = (),
    subjects: Iterable[Any] = (),
    visits: Iterable[Any] = (),
    records: Iterable[Any] = (),
    revisions: Iterable[Any] = (),
    queries: Iterable[Any] = (),
    sites: Iterable[Any] = (),
    users: Iterable[Any] = (),
    reference_data: Sequence[OdmReferenceData] = (),
    form_whitelist: Collection[int] | None = None,
    variable_whitelist: Collection[str] | None = None,
    metadata_version_oid: str = "MDV.001",
    metadata_version_name: str | None = None,
    file_oid: str | None = None,
    file_type: Literal["Snapshot", "Transactional"] | None = None,
    creation_datetime: str | None = None,
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    enrichment_pipeline: Any = None,
    include_deleted: bool = False,
) -> OdmArchive:
    """Build a complete, deterministic CDISC ODM 1.3.2 :class:`OdmArchive`.

    When ``file_type`` is ``None``, resolves to ``"Transactional"`` if
    ``include_deleted`` is ``True`` and ``"Snapshot"`` otherwise. Raises
    :class:`ValueError` when ``file_type="Snapshot"`` is combined with
    ``include_deleted=True``.
    """
    if file_type == "Snapshot" and include_deleted:
        raise ValueError(
            "file_type='Snapshot' cannot be combined with include_deleted=True because "
            "CDISC ODM 1.3.2 forbids TransactionType='Remove' in Snapshot files"
        )
    resolved_file_type: Literal["Snapshot", "Transactional"] = (
        file_type if file_type is not None else ("Transactional" if include_deleted else "Snapshot")
    )
    allow_remove = resolved_file_type == "Transactional"
    records_list = [
        rec
        for rec in records
        if (include_deleted and allow_remove) or not bool(_attr_or_key(rec, "deleted"))
    ]
    forms_list = list(forms)
    variables_list = list(variables)
    intervals_list = list(intervals)
    revisions_list = list(revisions)
    queries_list = list(queries)
    sites_list = list(sites)
    users_list = list(users)
    subjects_list = list(subjects)
    visits_list = list(visits)

    allowed_form_ids: set[int] | None = (
        {fid for raw_fid in form_whitelist if (fid := _extract_optional_int(raw_fid)) is not None}
        if form_whitelist is not None
        else None
    )
    allowed_var_names: set[str] | None = (
        {str(v) for v in variable_whitelist} if variable_whitelist is not None else None
    )
    is_whitelisted = allowed_form_ids is not None or allowed_var_names is not None

    if is_whitelisted:
        raw_form_key_to_id: dict[str, int] = {}
        if data_dictionary is not None:
            for f_obj in data_dictionary.forms:
                fid_dd = _extract_optional_int(f_obj.formId)
                if fid_dd is not None and f_obj.formKey:
                    raw_form_key_to_id[f_obj.formKey] = fid_dd
        for raw_f in forms_list:
            fid_raw = _extract_optional_int(_attr_or_key(raw_f, "form_id", "formId"))
            fk_raw = _extract_clean_str(_attr_or_key(raw_f, "form_key", "formKey"))
            if fid_raw is not None and fk_raw:
                raw_form_key_to_id[fk_raw] = fid_raw

        def _resolve_entity_form_id(obj: Any) -> int | None:
            fid_val = _extract_optional_int(_attr_or_key(obj, "form_id", "formId"))
            if fid_val is not None:
                return fid_val
            fk_val = _extract_clean_str(_attr_or_key(obj, "form_key", "formKey"))
            return raw_form_key_to_id.get(fk_val) if fk_val is not None else None

        if allowed_form_ids is not None:
            forms_list = [f for f in forms_list if _resolve_entity_form_id(f) in allowed_form_ids]
            variables_list = [
                v for v in variables_list if _resolve_entity_form_id(v) in allowed_form_ids
            ]
            records_list = [
                rec for rec in records_list if _resolve_entity_form_id(rec) in allowed_form_ids
            ]
        if allowed_var_names is not None:
            variables_list = [
                v
                for v in variables_list
                if str(_attr_or_key(v, "variable_name", "variableName", "name") or "")
                in allowed_var_names
            ]
        if data_dictionary is not None:
            data_dictionary = _filter_datadict_by_whitelists(
                data_dictionary,
                allowed_form_ids=allowed_form_ids,
                allowed_var_names=allowed_var_names,
                form_key_to_id=raw_form_key_to_id,
            )

        in_scope_record_ids: set[int] = {
            rid
            for rec in records_list
            if (rid := _extract_optional_int(_attr_or_key(rec, "record_id", "recordId")))
            is not None
        }
        in_scope_subject_keys: set[str] = {
            sk for rec in records_list if (sk := _resolve_odm_subject_key(rec)) is not None
        }
        in_scope_visit_ids: set[int] = {
            vid
            for rec in records_list
            if (vid := _extract_optional_int(_attr_or_key(rec, "visit_id", "visitId"))) is not None
        }

        subjects_list = [
            subj
            for subj in subjects_list
            if (subj_sk := _resolve_odm_subject_key(subj)) is not None
            and subj_sk in in_scope_subject_keys
        ]
        visits_list = [
            vis
            for vis in visits_list
            if (vis_id := _extract_optional_int(_attr_or_key(vis, "visit_id", "visitId")))
            is not None
            and vis_id in in_scope_visit_ids
        ]
        revisions_list = [
            rev
            for rev in revisions_list
            if (
                (rev_rid := _extract_optional_int(_attr_or_key(rev, "record_id", "recordId")))
                is not None
                and rev_rid in in_scope_record_ids
            )
            or (
                rev_rid is None
                and (rev_sk := _resolve_odm_subject_key(rev)) is not None
                and rev_sk in in_scope_subject_keys
            )
        ]
        queries_list = _prune_odm_queries_by_scope(
            queries_list,
            in_scope_record_ids=in_scope_record_ids,
            in_scope_subject_keys=in_scope_subject_keys,
            allowed_var_names=allowed_var_names,
        )

    s_name = _attr_or_key(study, "study_name", "studyName", "name") if study is not None else None
    s_desc = (
        _attr_or_key(study, "study_description", "studyDescription", "description")
        if study is not None
        else None
    )
    dd = data_dictionary or build_datadict_from_sdk_metadata(
        study_key,
        forms=forms_list,
        variables=variables_list,
        intervals=intervals_list,
        study_name=str(s_name) if s_name else None,
        study_description=str(s_desc) if s_desc else None,
    )
    merged_phi_keys: set[str] = set(custom_phi_keys or ())
    pipe_phi = getattr(enrichment_pipeline, "phi_keys", None)
    if isinstance(pipe_phi, Iterable) and not isinstance(pipe_phi, (str, bytes)):
        merged_phi_keys.update(str(k) for k in pipe_phi if k)
    merged_phi_keys.update(
        _collect_cdisc_identifier_phi_keys(
            data_dictionary=dd,
            variables=variables_list,
        )
    )
    effective_phi_keys: Collection[str] | None = merged_phi_keys or None
    reg = build_study_sensitivity_registry(effective_phi_keys)
    if metadata_version_oid == "MDV.001":
        dd_mdv_oid = dd.metadata.extraAttributes.get("metaDataVersionOID")
        if isinstance(dd_mdv_oid, str) and dd_mdv_oid.strip():
            metadata_version_oid = dd_mdv_oid.strip()

    # Ensure any Form referenced solely by Records exists in DataDictionary
    existing_form_keys = {f.formKey: f for f in dd.forms}
    form_id_to_key: dict[int, str] = {}
    for f_obj in dd.forms:
        if isinstance(f_obj.formId, int) and not isinstance(f_obj.formId, bool):
            form_id_to_key[f_obj.formId] = f_obj.formKey
    for raw_f in forms_list:
        fid = _attr_or_key(raw_f, "form_id", "formId")
        fk = _attr_or_key(raw_f, "form_key", "formKey")
        if isinstance(fid, int) and not isinstance(fid, bool) and fk:
            form_id_to_key[fid] = str(fk)

    extra_forms: list[Form] = []
    discovered_vars_by_fk: dict[str, set[str]] = {}
    form_key_by_record_id: dict[int, str] = {}
    enriched_rdata_by_rec_id: dict[int, dict[str, Any]] = {}
    inherited_sensitive_by_rec_id: dict[int, set[str]] = {}
    dd_var_labels: dict[tuple[str, str], str | None] = {
        (f_obj.formKey, v_obj.variableName): v_obj.label
        for f_obj in dd.forms
        for v_obj in f_obj.variables
    }
    for rec in records_list:
        rfk = _attr_or_key(rec, "form_key", "formKey")
        rfid = _attr_or_key(rec, "form_id", "formId")
        fk_resolved = (
            str(rfk).strip()
            if rfk
            else (form_id_to_key.get(rfid, f"FORM_{rfid}") if rfid is not None else "FORM_DEFAULT")
        )
        rid_for_fk = _extract_optional_int(_attr_or_key(rec, "record_id", "recordId"))
        if rid_for_fk is not None:
            form_key_by_record_id[rid_for_fk] = fk_resolved
        rec_data = _attr_or_key(rec, "record_data", "recordData")
        raw_map = dict(rec_data) if isinstance(rec_data, Mapping) else {}
        if allowed_var_names is not None:
            raw_map = {k: v for k, v in raw_map.items() if str(k) in allowed_var_names}
        renamed_pairs = _collect_renamed_variable_pairs(enrichment_pipeline, form_key=fk_resolved)
        inherited_sens: set[str] = set()
        if mask_phi and renamed_pairs:
            for src_var, tgt_var in renamed_pairs.items():
                src_lbl = dd_var_labels.get((fk_resolved, src_var))
                if reg.is_sensitive(src_var) or (
                    bool(src_lbl) and not reg.is_exempt(src_var) and reg.is_sensitive(src_lbl)
                ):
                    inherited_sens.add(tgt_var)
        enriched_map = _run_enrichment_record_map(
            enrichment_pipeline,
            raw_map,
            mask_phi=mask_phi,
            form_key=fk_resolved,
        )
        enriched_rdata_by_rec_id[id(rec)] = enriched_map
        inherited_sensitive_by_rec_id[id(rec)] = inherited_sens
        if enriched_map:
            discovered_vars_by_fk.setdefault(fk_resolved, set()).update(
                str(k) for k in enriched_map if str(k).strip()
            )
        if fk_resolved not in existing_form_keys:
            existing_form_keys[fk_resolved] = Form(
                formId=rfid if isinstance(rfid, int) else None,
                formKey=fk_resolved,
                formName=fk_resolved,
                extraAttributes={"repeating": "Yes"},
                variables=[],
            )
            extra_forms.append(existing_form_keys[fk_resolved])

    if not is_whitelisted:
        for q in queries_list:
            q_rid = _extract_optional_int(_attr_or_key(q, "record_id", "recordId"))
            q_var = _extract_clean_str(_attr_or_key(q, "variable"))
            if q_rid is not None and q_var is not None and q_rid in form_key_by_record_id:
                discovered_vars_by_fk.setdefault(form_key_by_record_id[q_rid], set()).add(q_var)

    updated_dd_forms: list[Form] = []
    for f_model in [*dd.forms, *extra_forms]:
        known_vnames = {v.variableName for v in f_model.variables}
        missing_vnames = sorted(discovered_vars_by_fk.get(f_model.formKey, set()) - known_vnames)
        if missing_vnames:
            merged_vars = [
                *f_model.variables,
                *[
                    Variable(
                        variableName=vn,
                        variableType="Text",
                        label=vn,
                        sequence=len(f_model.variables) + idx,
                    )
                    for idx, vn in enumerate(missing_vnames, 1)
                ],
            ]
            updated_dd_forms.append(f_model.model_copy(update={"variables": merged_vars}))
        else:
            updated_dd_forms.append(f_model)
    dd = dd.model_copy(update={"forms": updated_dd_forms})

    sorted_forms = sorted(dd.forms, key=lambda f: f.formKey or "")
    sorted_vars_by_form, oid_by_occ, _ = _allocate_item_oids(sorted_forms)
    item_oid_lookup: dict[tuple[str, str], tuple[str, str | None]] = {}
    ig_oid_by_form_key: dict[str, str] = {}
    for f_idx, f_model in enumerate(sorted_forms):
        preserved_ig = f_model.extraAttributes.get("itemGroupOID")
        ig_oid_by_form_key[f_model.formKey] = (
            preserved_ig.strip()
            if isinstance(preserved_ig, str) and preserved_ig.strip()
            else f"IG_{f_model.formKey}"
        )
        for v_idx, v_model in enumerate(sorted_vars_by_form[f_idx]):
            item_oid_lookup[(f_model.formKey, v_model.variableName)] = (
                oid_by_occ[(f_idx, v_idx)],
                v_model.label,
            )

    # Interval ID & Visit ID -> StudyEventOID lookup
    interval_oid_by_id: dict[int, str] = {}
    for iv in intervals_list:
        iv_id = _attr_or_key(iv, "interval_id", "intervalId")
        iv_name = _attr_or_key(iv, "interval_name", "intervalName")
        if isinstance(iv_id, int) and not isinstance(iv_id, bool):
            interval_oid_by_id[iv_id] = make_study_event_oid(iv_name or iv_id)

    visit_oid_by_id: dict[int, tuple[str, str | None]] = {}
    for vis in visits_list:
        vid = _attr_or_key(vis, "visit_id", "visitId")
        iv_name = _attr_or_key(vis, "interval_name", "intervalName")
        iv_id = _attr_or_key(vis, "interval_id", "intervalId")
        if isinstance(vid, int) and not isinstance(vid, bool):
            resolved_se = (
                make_study_event_oid(iv_name)
                if iv_name
                else (
                    interval_oid_by_id[iv_id]
                    if isinstance(iv_id, int) and iv_id in interval_oid_by_id
                    else make_study_event_oid(iv_id or vid)
                )
            )
            visit_oid_by_id[vid] = (resolved_se, str(vid))

    # Inferred site & user tokens
    inferred_sites: list[tuple[Any, str | None]] = []
    site_oid_by_record_id: dict[int, str] = {}
    subj_site_oid: dict[str, str] = {}
    for subj in subjects_list:
        sk = _attr_or_key(subj, "subject_key", "subjectKey")
        sid = _attr_or_key(subj, "site_id", "siteId")
        sname = _attr_or_key(subj, "site_name", "siteName")
        if sid is not None or sname:
            inferred_sites.append(
                (sid if sid is not None else sname, str(sname) if sname else None)
            )
            if sk:
                subj_site_oid[str(sk)] = make_location_oid(sid if sid is not None else sname)

    for rec in records_list:
        sid = _attr_or_key(rec, "site_id", "siteId")
        sname = _attr_or_key(rec, "site_name", "siteName")
        rid = _attr_or_key(rec, "record_id", "recordId")
        sk = _attr_or_key(rec, "subject_key", "subjectKey")
        if sid is not None or sname:
            tok = sid if sid is not None else sname
            inferred_sites.append((tok, str(sname) if sname else None))
            loc_oid = make_location_oid(tok)
            if isinstance(rid, int) and not isinstance(rid, bool):
                site_oid_by_record_id[rid] = loc_oid
            if sk and str(sk) not in subj_site_oid:
                subj_site_oid[str(sk)] = loc_oid

    inferred_users: list[Any] = []
    for rev in revisions_list:
        u = _attr_or_key(rev, "user", "role")
        if u:
            inferred_users.append(u)
        rsite = _attr_or_key(rev, "site_id", "siteId", "site_name", "siteName")
        if rsite is not None:
            inferred_sites.append((rsite, None))
    for q in queries_list:
        qcs = _attr_or_key(q, "query_comments", "queryComments") or ()
        if isinstance(qcs, Sequence) and not isinstance(qcs, (str, bytes)):
            for qc in qcs:
                qu = _attr_or_key(qc, "user")
                if qu:
                    inferred_users.append(qu)

    admin_data = map_sites_and_users_to_admin_data(
        study_key,
        sites=sites_list,
        users=users_list,
        inferred_site_tokens=inferred_sites,
        inferred_user_tokens=inferred_users,
        metadata_version_oid=metadata_version_oid,
        mask_phi=mask_phi,
        custom_phi_keys=effective_phi_keys,
    )
    default_loc_oid = admin_data.locations[0].oid

    archive_xml_ids: set[str] = set()
    audits_by_rec, all_audit_records = map_revisions_to_audit_records(
        revisions_list,
        default_location_oid=default_loc_oid,
        site_oid_by_record_id=site_oid_by_record_id,
        mask_phi=mask_phi,
        custom_phi_keys=effective_phi_keys,
        used_xml_ids=archive_xml_ids,
    )
    sensitive_record_variables: set[tuple[int, str]] = set()
    record_variable_labels: dict[tuple[int, str], str | None] = {}
    variable_labels: dict[str, str | None] = {}
    if mask_phi:
        for rec in records_list:
            rid_sens = _extract_optional_int(_attr_or_key(rec, "record_id", "recordId"))
            if rid_sens is not None:
                for sens_var in inherited_sensitive_by_rec_id.get(id(rec), ()):
                    sensitive_record_variables.add((rid_sens, sens_var))
        for q in queries_list:
            q_rid = _extract_optional_int(_attr_or_key(q, "record_id", "recordId"))
            q_var = _extract_clean_str(_attr_or_key(q, "variable"))
            if q_rid is not None and q_var is not None:
                q_fk = form_key_by_record_id.get(q_rid)
                if q_fk is not None and (q_fk, q_var) in item_oid_lookup:
                    q_item_oid, q_var_label = item_oid_lookup[(q_fk, q_var)]
                    record_variable_labels[(q_rid, q_var)] = q_var_label
                    if _is_cdisc_identifier_sensitive(reg, q_var, q_item_oid, label=q_var_label):
                        sensitive_record_variables.add((q_rid, q_var))
        for f_model in sorted_forms:
            for v_model in f_model.variables:
                v_name = v_model.variableName
                v_label = v_model.label
                if v_name not in variable_labels:
                    variable_labels[v_name] = v_label
                else:
                    existing_label = variable_labels[v_name]
                    if (
                        not _is_cdisc_identifier_sensitive(reg, v_name, label=existing_label)
                        and _is_cdisc_identifier_sensitive(reg, v_name, label=v_label)
                    ) or (existing_label is None and v_label is not None):
                        variable_labels[v_name] = v_label

    ann_by_rec_var, ann_by_rec, ann_by_subj, unattached_anns = map_queries_to_annotations(
        queries_list,
        mask_phi=mask_phi,
        custom_phi_keys=effective_phi_keys,
        used_xml_ids=archive_xml_ids,
        variable_labels=variable_labels or None,
        record_variable_labels=record_variable_labels or None,
        sensitive_record_variables=sensitive_record_variables or None,
    )
    queried_vars_by_rec: dict[int, set[str]] = {}
    for q_rid, vn in ann_by_rec_var:
        queried_vars_by_rec.setdefault(q_rid, set()).add(vn)

    # Group records deterministically:
    # - Subject-assigned records: Subject -> (StudyEventOID, RepeatKey) -> FormOID -> [ItemGroupData]
    #   (wrapping visitless subject records in SE.UNSCHEDULED for strict ODM 1.3.2 XSD compliance)
    # - Unassigned (subjectless) records: ReferenceData -> [ItemGroupData]
    grouped_clinical: dict[
        str, dict[tuple[str, str | None], dict[str, list[OdmItemGroupData]]]
    ] = {}
    unassigned_ref_item_groups: list[OdmItemGroupData] = []
    referenced_event_oids: set[str] = set()

    def _resolve_clean_subject_key(r: Any) -> str | None:
        raw_sk = _attr_or_key(r, "subject_key", "subjectKey", "subject_id", "subjectId")
        if raw_sk is None or isinstance(raw_sk, bool):
            return None
        cleaned = str(raw_sk).strip()
        return cleaned or None

    def _has_event_binding(vid_val: Any, iv_val: Any) -> bool:
        if isinstance(vid_val, int) and not isinstance(vid_val, bool) and vid_val > 0:
            return True
        return iv_val is not None and str(iv_val).strip() not in {"", "0", "-1"}

    def _resolve_interval_event_oid(r: Any) -> str | None:
        iv_name_v = _attr_or_key(r, "interval_name", "intervalName")
        if iv_name_v is not None and str(iv_name_v).strip():
            return make_study_event_oid(iv_name_v)
        iv_id_v = _attr_or_key(r, "interval_id", "intervalId")
        if isinstance(iv_id_v, int) and not isinstance(iv_id_v, bool) and iv_id_v > 0:
            return interval_oid_by_id.get(iv_id_v) or make_study_event_oid(iv_id_v)
        if iv_id_v is not None and str(iv_id_v).strip() not in {"", "0", "-1"}:
            return make_study_event_oid(iv_id_v)
        return None

    def _rec_sort_key(r: Any) -> tuple[int, str, str, str, int, str]:
        sk_opt = _resolve_clean_subject_key(r)
        vid_v = _attr_or_key(r, "visit_id", "visitId")
        iv_v = _attr_or_key(r, "interval_name", "intervalName", "interval_id", "intervalId")
        explicit_se_v = _attr_or_key(r, "study_event_oid", "studyEventOid")
        if sk_opt is not None and explicit_se_v and str(explicit_se_v).strip():
            se_v = str(explicit_se_v).strip()
        elif sk_opt is not None and _has_event_binding(vid_v, iv_v):
            if isinstance(vid_v, int) and not isinstance(vid_v, bool) and vid_v in visit_oid_by_id:
                se_v = visit_oid_by_id[vid_v][0]
            else:
                se_v = _resolve_interval_event_oid(r) or make_study_event_oid(vid_v)
        else:
            se_v = UNSCHEDULED_EVENT_OID
        fk_v = str(_attr_or_key(r, "form_key", "formKey") or "")
        rid_v = _attr_or_key(r, "record_id", "recordId")
        rid_int = int(rid_v) if isinstance(rid_v, int) and not isinstance(rid_v, bool) else 0
        roid_v = str(_attr_or_key(r, "record_oid", "recordOid") or "")
        return (0 if sk_opt is not None else 1, sk_opt or "", se_v, fk_v, rid_int, roid_v)

    sensitive_var_cache: dict[tuple[str, str], bool] = {}

    for rec in sorted(records_list, key=_rec_sort_key):
        subj_key = _resolve_clean_subject_key(rec)
        vid = _attr_or_key(rec, "visit_id", "visitId")
        iv_tok = _attr_or_key(rec, "interval_name", "intervalName", "interval_id", "intervalId")
        explicit_se_oid = _attr_or_key(rec, "study_event_oid", "studyEventOid")
        explicit_se_rep = _attr_or_key(rec, "study_event_repeat_key", "studyEventRepeatKey")
        has_event = subj_key is not None and _has_event_binding(vid, iv_tok)
        se_oid: str | None = None
        se_rep: str | None = None
        if subj_key is not None:
            if explicit_se_oid and str(explicit_se_oid).strip():
                se_oid = str(explicit_se_oid).strip()
                if explicit_se_rep is not None and str(explicit_se_rep).strip():
                    se_rep = str(explicit_se_rep).strip()
                elif isinstance(vid, int) and not isinstance(vid, bool) and vid > 0:
                    se_rep = visit_oid_by_id[vid][1] if vid in visit_oid_by_id else str(vid)
            elif has_event:
                if isinstance(vid, int) and not isinstance(vid, bool) and vid > 0:
                    if vid in visit_oid_by_id:
                        se_oid, se_rep = visit_oid_by_id[vid]
                    else:
                        se_oid = _resolve_interval_event_oid(rec) or make_study_event_oid(vid)
                        se_rep = str(vid)
                else:
                    se_oid = _resolve_interval_event_oid(rec) or make_study_event_oid(iv_tok)
                    se_rep = None
            else:
                se_oid = UNSCHEDULED_EVENT_OID
                se_rep = None
            referenced_event_oids.add(se_oid)

        rfk = _attr_or_key(rec, "form_key", "formKey")
        rfid = _attr_or_key(rec, "form_id", "formId")
        form_oid = (
            str(rfk).strip()
            if rfk
            else (form_id_to_key.get(rfid, f"FORM_{rfid}") if rfid is not None else "FORM_DEFAULT")
        )
        ig_oid = ig_oid_by_form_key.get(form_oid, f"IG_{form_oid}")
        rid_raw = _attr_or_key(rec, "record_id", "recordId")
        rid_int = (
            int(rid_raw) if isinstance(rid_raw, int) and not isinstance(rid_raw, bool) else None
        )
        rid_str = (
            str(rid_int)
            if rid_int is not None
            else (str(rid_raw).strip() if isinstance(rid_raw, str) and rid_raw.strip() else None)
        )
        roid_raw = _attr_or_key(rec, "record_oid", "recordOid")
        ig_repeat_key = rid_str if rid_str is not None else (str(roid_raw) if roid_raw else None)
        tx_type = "Remove" if (allow_remove and bool(_attr_or_key(rec, "deleted"))) else None

        rec_data_map = enriched_rdata_by_rec_id.get(id(rec), {})
        inherited_sens_vars = inherited_sensitive_by_rec_id.get(id(rec), set())

        # Also include any queried variable on this record as IsNull="Yes" if absent from rec_data_map
        queried_vars_for_rec: set[str] | frozenset[str] = (
            queried_vars_by_rec.get(rid_int, frozenset()) if rid_int is not None else frozenset()
        )
        all_var_names = sorted(set(rec_data_map.keys()) | queried_vars_for_rec)

        rec_audits = audits_by_rec.get(rid_int, []) if rid_int is not None else []
        latest_audit_id = rec_audits[-1].id if rec_audits else None

        item_objs: list[OdmItemData] = []
        for var_name in all_var_names:
            lookup_entry = item_oid_lookup.get((form_oid, var_name))
            if lookup_entry is None:
                if is_whitelisted:
                    continue
                item_oid, var_label = var_name, None
            else:
                item_oid, var_label = lookup_entry
            raw_val = rec_data_map.get(var_name)
            if mask_phi and raw_val is not None and var_name in inherited_sens_vars:
                masked_val: Any = MASKED_SENTINEL
            elif mask_phi and raw_val is not None:
                sens_key = (form_oid, var_name)
                is_sens = sensitive_var_cache.get(sens_key)
                if is_sens is None:
                    is_sens = _is_cdisc_identifier_sensitive(
                        reg, var_name, item_oid, label=var_label
                    )
                    sensitive_var_cache[sens_key] = is_sens
                masked_val = _mask_scalar_if_sensitive(
                    raw_val,
                    var_name=var_name,
                    item_oid=item_oid,
                    label=var_label,
                    mask_phi=True,
                    registry=reg,
                    as_sdtm=False,
                    is_sensitive=is_sens,
                )
            else:
                masked_val = raw_val
            val_str, is_null = _format_odm_item_value(masked_val)
            raw_var_anns = (
                ann_by_rec_var.get((rid_int, var_name), ()) if rid_int is not None else ()
            )
            latest_ann_id = raw_var_anns[-1].id if raw_var_anns else None
            var_anns = tuple(ann.model_copy(update={"id": None}) for ann in raw_var_anns)
            item_objs.append(
                OdmItemData(
                    itemOID=item_oid,
                    value=val_str,
                    isNull=is_null,
                    auditRecordID=latest_audit_id,
                    annotationID=latest_ann_id,
                    annotations=var_anns,
                )
            )

        inline_audit = rec_audits[-1].model_copy(update={"id": None}) if rec_audits else None
        rec_anns = (
            tuple(ann.model_copy(update={"id": None}) for ann in ann_by_rec.get(rid_int, ()))
            if rid_int is not None
            else ()
        )

        ig_data = OdmItemGroupData(
            itemGroupOID=ig_oid,
            itemGroupRepeatKey=ig_repeat_key,
            transactionType=tx_type,
            auditRecord=inline_audit,
            annotations=rec_anns,
            items=tuple(item_objs),
        )
        if subj_key is None:
            unassigned_ref_item_groups.append(ig_data)
            continue
        assert se_oid is not None
        grouped_clinical.setdefault(subj_key, {}).setdefault((se_oid, se_rep), {}).setdefault(
            form_oid, []
        ).append(ig_data)

    # Ensure subjects without records (e.g. subject-level queries or enrolled subjects) appear
    for sk_only in sorted(
        {
            str(_attr_or_key(s, "subject_key", "subjectKey"))
            for s in subjects_list
            if _attr_or_key(s, "subject_key", "subjectKey")
        }
        | set(ann_by_subj.keys())
    ):
        grouped_clinical.setdefault(sk_only, {})

    # Ensure StudyEventDef entries exist in DataDictionary for all referenced StudyEventOIDs
    visits_extra = list(dd.metadata.extraAttributes.get("visits") or [])
    known_se_oids = {
        str(v.get("oid")) for v in visits_extra if isinstance(v, dict) and v.get("oid")
    }
    all_form_refs = [
        {"formOid": f.formKey, "orderNumber": idx, "mandatory": "No"}
        for idx, f in enumerate(sorted_forms, 1)
    ]
    added_se = False
    for se_oid in sorted(referenced_event_oids):
        if se_oid not in known_se_oids:
            known_se_oids.add(se_oid)
            added_se = True
            is_unsched = se_oid == UNSCHEDULED_EVENT_OID
            visits_extra.append(
                {
                    "oid": se_oid,
                    "name": "Unscheduled" if is_unsched else se_oid,
                    "repeating": "Yes",
                    "type": "Unscheduled" if is_unsched else "Scheduled",
                    "forms": all_form_refs,
                }
            )
    if added_se:
        new_extra = dict(dd.metadata.extraAttributes)
        new_extra["visits"] = visits_extra
        proto_dict = dict(new_extra.get("protocol") or {})
        existing_proto_refs = list(proto_dict.get("studyEventRefs") or [])
        known_proto_oids = {
            str(r.get("studyEventOid")) for r in existing_proto_refs if isinstance(r, dict)
        }
        for se_oid in sorted(known_se_oids):
            if se_oid not in known_proto_oids:
                existing_proto_refs.append(
                    {
                        "studyEventOid": se_oid,
                        "orderNumber": len(existing_proto_refs) + 1,
                        "mandatory": "No",
                    }
                )
        proto_dict["studyEventRefs"] = existing_proto_refs
        new_extra["protocol"] = proto_dict
        dd = dd.model_copy(
            update={"metadata": dd.metadata.model_copy(update={"extraAttributes": new_extra})}
        )

    subject_models: list[OdmSubjectData] = []
    for subj_key in sorted(grouped_clinical):
        events_map = grouped_clinical[subj_key]
        se_models: list[OdmStudyEventData] = []
        for se_oid, se_rep in sorted(events_map, key=lambda k: (k[0], k[1] or "")):
            forms_map = events_map[(se_oid, se_rep)]
            form_models_out: list[OdmFormData] = []
            for form_oid in sorted(forms_map):
                ig_list = forms_map[form_oid]
                form_models_out.append(
                    OdmFormData(
                        formOID=form_oid,
                        itemGroups=tuple(ig_list),
                    )
                )
            se_models.append(
                OdmStudyEventData(
                    studyEventOID=se_oid,
                    studyEventRepeatKey=se_rep,
                    forms=tuple(form_models_out),
                )
            )
        subj_anns = tuple(
            ann.model_copy(update={"id": None}) for ann in ann_by_subj.get(subj_key, ())
        )
        subject_models.append(
            OdmSubjectData(
                subjectKey=subj_key,
                siteLocationOID=subj_site_oid.get(subj_key, default_loc_oid),
                annotations=subj_anns,
                studyEvents=tuple(se_models),
                forms=(),
            )
        )

    all_global_anns: list[OdmAnnotation] = []
    for (_, _), anns in sorted(ann_by_rec_var.items()):
        all_global_anns.extend(anns)
    for _, anns in sorted(ann_by_rec.items()):
        all_global_anns.extend(anns)
    for _, anns in sorted(ann_by_subj.items()):
        all_global_anns.extend(anns)
    all_global_anns.extend(unattached_anns)
    all_global_anns.sort(key=lambda a: a.seq_num)

    clinical_container = OdmClinicalData(
        studyOID=study_key,
        metaDataVersionOID=metadata_version_oid,
        subjects=tuple(subject_models),
        auditRecords=tuple(all_audit_records),
        annotations=tuple(all_global_anns),
    )

    timestamp_candidates: list[Any] = [dd.metadata.generatedAt]
    for rec in records_list:
        timestamp_candidates.append(_attr_or_key(rec, "date_modified", "dateModified"))
        timestamp_candidates.append(_attr_or_key(rec, "date_created", "dateCreated"))
    for rev in revisions_list:
        timestamp_candidates.append(_attr_or_key(rev, "date_created", "dateCreated"))
    resolved_creation_dt = (
        normalize_odm_datetime(creation_datetime, strict=True)
        if creation_datetime is not None
        else _collect_max_snapshot_datetime(timestamp_candidates)
    )

    final_reference_data: list[OdmReferenceData] = list(reference_data)
    if unassigned_ref_item_groups:
        merged_into_existing = False
        for ref_idx, ref_entry in enumerate(final_reference_data):
            if (
                ref_entry.study_oid == study_key
                and ref_entry.metadata_version_oid == metadata_version_oid
            ):
                final_reference_data[ref_idx] = ref_entry.model_copy(
                    update={"item_groups": (*ref_entry.item_groups, *unassigned_ref_item_groups)}
                )
                merged_into_existing = True
                break
        if not merged_into_existing:
            final_reference_data.append(
                OdmReferenceData(
                    studyOID=study_key,
                    metaDataVersionOID=metadata_version_oid,
                    itemGroups=tuple(unassigned_ref_item_groups),
                )
            )

    return OdmArchive(
        fileOID=file_oid or f"ODM.{make_oid_slug(study_key)}",
        fileType=resolved_file_type,
        odmVersion="1.3.2",
        creationDateTime=resolved_creation_dt,
        originator="imednet-toolkit",
        sourceSystem="imednet",
        metaDataVersionOID=metadata_version_oid,
        metaDataVersionName=metadata_version_name or "Study Metadata and Clinical Archive",
        dataDictionary=dd,
        adminData=(admin_data,),
        referenceData=tuple(final_reference_data),
        clinicalData=(clinical_container,),
    )


def _merge_dict_list_by_key(
    prior_items: Sequence[Any],
    delta_items: Sequence[Any],
    key_field: str,
) -> list[Any]:
    """Union two lists of mapping items by *key_field*, preserving prior order."""
    merged: list[Any] = []
    index_by_key: dict[str, int] = {}
    for entry in prior_items:
        if isinstance(entry, Mapping):
            key_val = entry.get(key_field)
            if isinstance(key_val, str) and key_val.strip():
                index_by_key[key_val.strip()] = len(merged)
            merged.append(dict(entry))
        else:
            merged.append(entry)
    for entry in delta_items:
        if isinstance(entry, Mapping):
            key_val = entry.get(key_field)
            if isinstance(key_val, str) and key_val.strip():
                norm_key = key_val.strip()
                if norm_key in index_by_key:
                    idx = index_by_key[norm_key]
                    existing = merged[idx]
                    if isinstance(existing, Mapping):
                        merged[idx] = {**existing, **entry}
                    else:
                        merged[idx] = dict(entry)
                else:
                    index_by_key[norm_key] = len(merged)
                    merged.append(dict(entry))
            else:
                merged.append(dict(entry))
        elif entry not in merged:
            merged.append(entry)
    return merged


def _merge_variables(
    prior_vars: Sequence[Variable],
    delta_vars: Sequence[Variable],
) -> list[Variable]:
    """Merge two variable lists by ``variableName``, preserving prior metadata attributes."""
    merged: list[Variable] = list(prior_vars)
    idx_by_name: dict[str, int] = {v.variableName: i for i, v in enumerate(merged)}
    for d_var in delta_vars:
        if d_var.variableName in idx_by_name:
            idx = idx_by_name[d_var.variableName]
            p_var = merged[idx]
            p_extra = dict(p_var.extraAttributes)
            d_extra = dict(d_var.extraAttributes)
            merged_extra = {**p_extra, **d_extra}
            if isinstance(p_extra.get("measurementUnits"), Sequence) and isinstance(
                d_extra.get("measurementUnits"), Sequence
            ):
                merged_extra["measurementUnits"] = _merge_dict_list_by_key(
                    p_extra["measurementUnits"],
                    d_extra["measurementUnits"],
                    "oid",
                )
            elif "measurementUnits" in p_extra and "measurementUnits" not in d_extra:
                merged_extra["measurementUnits"] = p_extra["measurementUnits"]
            merged[idx] = p_var.model_copy(
                update={
                    "label": d_var.label or p_var.label,
                    "variableType": d_var.variableType or p_var.variableType,
                    "choices": d_var.choices or p_var.choices,
                    "extraAttributes": merged_extra,
                }
            )
        else:
            idx_by_name[d_var.variableName] = len(merged)
            merged.append(d_var)
    return merged


def _is_synthetic_reference_item_group(ref_ig: Any) -> bool:
    """Return True when *ref_ig* matches a bare auto-synthesized ReferenceData ItemGroupDef."""
    if not ref_ig.variables:
        return False
    for var in ref_ig.variables:
        if var.choices or var.variableType not in (None, "Text"):
            return False
        if var.label is not None and var.label != var.variableName:
            return False
        extra_keys = {k for k in var.extraAttributes if k != "itemOID"}
        if extra_keys:
            return False
    return True


def _merge_data_dictionaries(
    prior_dd: DataDictionary,
    delta_dd: DataDictionary,
) -> DataDictionary:
    """Immutably merge *delta_dd* into *prior_dd*, retaining prior forms, units, and visits."""
    merged_forms: list[Form] = list(prior_dd.forms)
    form_idx_by_key: dict[str, int] = {f.formKey: i for i, f in enumerate(merged_forms)}
    for d_form in delta_dd.forms:
        if d_form.formKey in form_idx_by_key:
            idx = form_idx_by_key[d_form.formKey]
            p_form = merged_forms[idx]
            merged_vars = _merge_variables(p_form.variables, d_form.variables)
            merged_var_by_name = {v.variableName: v for v in merged_vars}
            merged_form_extra = {**p_form.extraAttributes, **d_form.extraAttributes}
            merged_igs = [
                ig.model_copy(
                    update={
                        "variables": [
                            merged_var_by_name.get(v.variableName, v) for v in ig.variables
                        ]
                    }
                )
                for ig in p_form.itemGroups
            ]
            ig_oids = {ig.oid for ig in merged_igs if ig.oid}
            for d_ig in d_form.itemGroups:
                if not d_ig.oid or d_ig.oid not in ig_oids:
                    merged_igs.append(d_ig)
                    if d_ig.oid:
                        ig_oids.add(d_ig.oid)
            merged_forms[idx] = p_form.model_copy(
                update={
                    "formName": d_form.formName or p_form.formName,
                    "variables": merged_vars,
                    "itemGroups": merged_igs,
                    "extraAttributes": merged_form_extra,
                }
            )
        else:
            form_idx_by_key[d_form.formKey] = len(merged_forms)
            merged_forms.append(d_form)

    p_meta_extra = dict(prior_dd.metadata.extraAttributes)
    d_meta_extra = dict(delta_dd.metadata.extraAttributes)
    merged_meta_extra = {**p_meta_extra, **d_meta_extra}

    if isinstance(p_meta_extra.get("visits"), Sequence) or isinstance(
        d_meta_extra.get("visits"), Sequence
    ):
        p_visits = (
            p_meta_extra["visits"] if isinstance(p_meta_extra.get("visits"), Sequence) else ()
        )
        d_visits = (
            d_meta_extra["visits"] if isinstance(d_meta_extra.get("visits"), Sequence) else ()
        )
        merged_meta_extra["visits"] = _merge_dict_list_by_key(p_visits, d_visits, "oid")

    if isinstance(p_meta_extra.get("measurementUnits"), Sequence) or isinstance(
        d_meta_extra.get("measurementUnits"), Sequence
    ):
        p_units = (
            p_meta_extra["measurementUnits"]
            if isinstance(p_meta_extra.get("measurementUnits"), Sequence)
            else ()
        )
        d_units = (
            d_meta_extra["measurementUnits"]
            if isinstance(d_meta_extra.get("measurementUnits"), Sequence)
            else ()
        )
        merged_meta_extra["measurementUnits"] = _merge_dict_list_by_key(p_units, d_units, "oid")

    if isinstance(p_meta_extra.get("codeLists"), Sequence) or isinstance(
        d_meta_extra.get("codeLists"), Sequence
    ):
        p_cls = (
            p_meta_extra["codeLists"] if isinstance(p_meta_extra.get("codeLists"), Sequence) else ()
        )
        d_cls = (
            d_meta_extra["codeLists"] if isinstance(d_meta_extra.get("codeLists"), Sequence) else ()
        )
        merged_meta_extra["codeLists"] = _merge_dict_list_by_key(p_cls, d_cls, "oid")

    p_proto = p_meta_extra.get("protocol")
    d_proto = d_meta_extra.get("protocol")
    if isinstance(p_proto, Mapping) or isinstance(d_proto, Mapping):
        merged_proto = {
            **(dict(p_proto) if isinstance(p_proto, Mapping) else {}),
            **(dict(d_proto) if isinstance(d_proto, Mapping) else {}),
        }
        p_se_refs = (
            p_proto.get("studyEventRefs", ())
            if isinstance(p_proto, Mapping) and isinstance(p_proto.get("studyEventRefs"), Sequence)
            else ()
        )
        d_se_refs = (
            d_proto.get("studyEventRefs", ())
            if isinstance(d_proto, Mapping) and isinstance(d_proto.get("studyEventRefs"), Sequence)
            else ()
        )
        if p_se_refs or d_se_refs:
            merged_proto["studyEventRefs"] = _merge_dict_list_by_key(
                p_se_refs, d_se_refs, "studyEventOid"
            )
        merged_meta_extra["protocol"] = merged_proto

    merged_ref_igs = [
        ig for ig in prior_dd.referenceItemGroups if not _is_synthetic_reference_item_group(ig)
    ]
    known_ref_ig_oids = {ig.oid for ig in merged_ref_igs if ig.oid}
    for d_ref_ig in delta_dd.referenceItemGroups:
        if not d_ref_ig.oid or d_ref_ig.oid not in known_ref_ig_oids:
            merged_ref_igs.append(d_ref_ig)
            if d_ref_ig.oid:
                known_ref_ig_oids.add(d_ref_ig.oid)

    merged_unassigned = list(prior_dd.unassignedBusinessLogic)
    known_rule_ids = {r.id for r in merged_unassigned if r.id}
    for d_rule in delta_dd.unassignedBusinessLogic:
        if not d_rule.id or d_rule.id not in known_rule_ids:
            merged_unassigned.append(d_rule)
            if d_rule.id:
                known_rule_ids.add(d_rule.id)

    merged_metadata = prior_dd.metadata.model_copy(
        update={
            "studyKey": delta_dd.metadata.studyKey or prior_dd.metadata.studyKey,
            "generatedAt": delta_dd.metadata.generatedAt or prior_dd.metadata.generatedAt,
            "extraAttributes": merged_meta_extra,
        }
    )
    return prior_dd.model_copy(
        update={
            "metadata": merged_metadata,
            "forms": merged_forms,
            "referenceItemGroups": merged_ref_igs,
            "unassignedBusinessLogic": merged_unassigned,
        }
    )


def _merge_metadata_versions(
    prior_archive: OdmArchive,
    delta_archive: OdmArchive,
) -> tuple[DataDictionary, tuple[OdmMetaDataVersion, ...], str, str | None]:
    """Preserve historical ``OdmMetaDataVersion`` entries and update or append the active MDV."""
    delta_oid = delta_archive.metadata_version_oid
    delta_name = delta_archive.metadata_version_name
    prior_mdvs = list(prior_archive.metadata_versions)

    if not prior_mdvs and not delta_archive.metadata_versions:
        if delta_oid == prior_archive.metadata_version_oid:
            merged_dd = _merge_data_dictionaries(
                prior_archive.data_dictionary, delta_archive.data_dictionary
            )
            return (
                merged_dd,
                (),
                delta_oid,
                delta_name or prior_archive.metadata_version_name,
            )
        prior_mdvs = [
            OdmMetaDataVersion(
                oid=prior_archive.metadata_version_oid,
                name=prior_archive.metadata_version_name or prior_archive.metadata_version_oid,
                dataDictionary=prior_archive.data_dictionary,
            )
        ]

    if not prior_mdvs:
        prior_mdvs = [
            OdmMetaDataVersion(
                oid=prior_archive.metadata_version_oid,
                name=prior_archive.metadata_version_name or prior_archive.metadata_version_oid,
                dataDictionary=prior_archive.data_dictionary,
            )
        ]

    mdv_idx_by_oid: dict[str, int] = {m.oid: i for i, m in enumerate(prior_mdvs)}
    delta_mdv_entries: list[OdmMetaDataVersion] = (
        list(delta_archive.metadata_versions)
        if delta_archive.metadata_versions
        else [
            OdmMetaDataVersion(
                oid=delta_oid,
                name=delta_name or delta_oid,
                dataDictionary=delta_archive.data_dictionary,
            )
        ]
    )

    for d_mdv in delta_mdv_entries:
        if d_mdv.oid in mdv_idx_by_oid:
            idx = mdv_idx_by_oid[d_mdv.oid]
            p_mdv = prior_mdvs[idx]
            merged_mdv_dd = _merge_data_dictionaries(p_mdv.data_dictionary, d_mdv.data_dictionary)
            prior_mdvs[idx] = p_mdv.model_copy(
                update={
                    "name": p_mdv.name or d_mdv.name,
                    "description": p_mdv.description or d_mdv.description,
                    "include": p_mdv.include or d_mdv.include,
                    "data_dictionary": merged_mdv_dd,
                }
            )
        else:
            mdv_idx_by_oid[d_mdv.oid] = len(prior_mdvs)
            prior_mdvs.append(d_mdv)

    active_idx = mdv_idx_by_oid.get(delta_oid)
    active_dd = (
        prior_mdvs[active_idx].data_dictionary
        if active_idx is not None
        else _merge_data_dictionaries(prior_archive.data_dictionary, delta_archive.data_dictionary)
    )
    active_name = (
        prior_mdvs[active_idx].name
        if active_idx is not None
        else (delta_name or prior_archive.metadata_version_name)
    )
    return active_dd, tuple(prior_mdvs), delta_oid, active_name


def _merge_odm_user(prior: OdmUser, delta: OdmUser) -> OdmUser:
    """Merge non-null delta fields from *delta* over *prior* for a matching ``OdmUser``."""
    return prior.model_copy(
        update={
            "user_type": delta.user_type if delta.user_type is not None else prior.user_type,
            "login_name": delta.login_name if delta.login_name is not None else prior.login_name,
            "display_name": (
                delta.display_name if delta.display_name is not None else prior.display_name
            ),
            "full_name": delta.full_name if delta.full_name is not None else prior.full_name,
            "first_name": delta.first_name if delta.first_name is not None else prior.first_name,
            "last_name": delta.last_name if delta.last_name is not None else prior.last_name,
            "organization": (
                delta.organization if delta.organization is not None else prior.organization
            ),
            "email": delta.email if delta.email is not None else prior.email,
            "phone": delta.phone if delta.phone is not None else prior.phone,
            "location_refs": tuple(dict.fromkeys((*prior.location_refs, *delta.location_refs))),
            "extra_attributes": {**prior.extra_attributes, **delta.extra_attributes},
        }
    )


def _merge_odm_location(prior: OdmLocation, delta: OdmLocation) -> OdmLocation:
    """Merge delta updates into *prior* while preserving the union of ``metadata_version_refs``."""
    existing_refs = list(prior.metadata_version_refs)
    ref_idx_by_key = {(r.study_oid, r.metadata_version_oid): i for i, r in enumerate(existing_refs)}
    for d_ref in delta.metadata_version_refs:
        rk = (d_ref.study_oid, d_ref.metadata_version_oid)
        if rk in ref_idx_by_key:
            existing_refs[ref_idx_by_key[rk]] = d_ref
        else:
            ref_idx_by_key[rk] = len(existing_refs)
            existing_refs.append(d_ref)
    return prior.model_copy(
        update={
            "name": delta.name or prior.name,
            "location_type": delta.location_type or prior.location_type,
            "metadata_version_refs": tuple(existing_refs),
            "extra_attributes": {**prior.extra_attributes, **delta.extra_attributes},
        }
    )


def _merge_odm_signature_def(prior: OdmSignatureDef, delta: OdmSignatureDef) -> OdmSignatureDef:
    """Merge non-null delta fields from *delta* over *prior* for a matching ``OdmSignatureDef``."""
    return prior.model_copy(
        update={
            "meaning": delta.meaning or prior.meaning,
            "legal_reason": delta.legal_reason or prior.legal_reason,
            "methodology": (
                delta.methodology if delta.methodology is not None else prior.methodology
            ),
            "extra_attributes": {**prior.extra_attributes, **delta.extra_attributes},
        }
    )


def _merge_admin_data(
    prior_admins: Sequence[OdmAdminData],
    delta_admins: Sequence[OdmAdminData],
) -> tuple[OdmAdminData, ...]:
    """Union ``OdmAdminData`` containers by ``study_oid`` and upsert child OIDs."""
    merged: list[OdmAdminData] = list(prior_admins)
    idx_by_study: dict[str | None, int] = {ad.study_oid: i for i, ad in enumerate(merged)}

    for d_ad in delta_admins:
        if d_ad.study_oid not in idx_by_study:
            idx_by_study[d_ad.study_oid] = len(merged)
            merged.append(d_ad)
            continue

        idx = idx_by_study[d_ad.study_oid]
        p_ad = merged[idx]

        users_out = list(p_ad.users)
        user_idx_by_oid = {u.oid: i for i, u in enumerate(users_out)}
        for d_user in d_ad.users:
            if d_user.oid in user_idx_by_oid:
                u_idx = user_idx_by_oid[d_user.oid]
                users_out[u_idx] = _merge_odm_user(users_out[u_idx], d_user)
            else:
                user_idx_by_oid[d_user.oid] = len(users_out)
                users_out.append(d_user)

        locs_out = list(p_ad.locations)
        loc_idx_by_oid = {loc.oid: i for i, loc in enumerate(locs_out)}
        for d_loc in d_ad.locations:
            if d_loc.oid in loc_idx_by_oid:
                l_idx = loc_idx_by_oid[d_loc.oid]
                locs_out[l_idx] = _merge_odm_location(locs_out[l_idx], d_loc)
            else:
                loc_idx_by_oid[d_loc.oid] = len(locs_out)
                locs_out.append(d_loc)

        sigs_out = list(p_ad.signature_defs)
        sig_idx_by_oid = {s.oid: i for i, s in enumerate(sigs_out)}
        for d_sig in d_ad.signature_defs:
            if d_sig.oid in sig_idx_by_oid:
                s_idx = sig_idx_by_oid[d_sig.oid]
                sigs_out[s_idx] = _merge_odm_signature_def(sigs_out[s_idx], d_sig)
            else:
                sig_idx_by_oid[d_sig.oid] = len(sigs_out)
                sigs_out.append(d_sig)

        merged[idx] = p_ad.model_copy(
            update={
                "users": tuple(users_out),
                "locations": tuple(locs_out),
                "signature_defs": tuple(sigs_out),
                "extra_attributes": {**p_ad.extra_attributes, **d_ad.extra_attributes},
            }
        )

    return tuple(merged)


_PoolEntryT = TypeVar("_PoolEntryT", OdmAuditRecord, OdmSignature, OdmAnnotation)


def _merge_pool_entries(
    prior_entries: Sequence[_PoolEntryT],
    delta_entries: Sequence[_PoolEntryT],
) -> tuple[_PoolEntryT, ...]:
    """Union ODM pool entries, replacing colliding IDs with newer delta entries."""
    merged: list[_PoolEntryT] = list(prior_entries)
    idx_by_id: dict[str, int] = {
        entry.id: i for i, entry in enumerate(merged) if entry.id is not None
    }
    for d_entry in delta_entries:
        if d_entry.id is not None:
            if d_entry.id in idx_by_id:
                merged[idx_by_id[d_entry.id]] = d_entry
            else:
                idx_by_id[d_entry.id] = len(merged)
                merged.append(d_entry)
        elif d_entry not in merged:
            merged.append(d_entry)
    return tuple(merged)


def _merge_annotation_entries(
    prior_entries: Sequence[OdmAnnotation],
    delta_entries: Sequence[OdmAnnotation],
    *,
    filter_removed: bool = False,
) -> tuple[OdmAnnotation, ...]:
    """Union ``OdmAnnotation`` entries and assign unique 1-based ``seq_num`` values."""
    if not filter_removed:
        merged_all = _merge_pool_entries(prior_entries, delta_entries)
        return tuple(
            ann if ann.seq_num == idx else ann.model_copy(update={"seq_num": idx})
            for idx, ann in enumerate(merged_all, start=1)
        )

    merged: list[OdmAnnotation | None] = [
        entry for entry in prior_entries if entry.transaction_type != "Remove"
    ]
    idx_by_id: dict[str, int] = {
        entry.id: i for i, entry in enumerate(merged) if entry is not None and entry.id is not None
    }
    for d_entry in delta_entries:
        if d_entry.transaction_type == "Remove":
            if d_entry.id is not None:
                existing_idx = idx_by_id.pop(d_entry.id, None)
                if existing_idx is not None:
                    merged[existing_idx] = None
            else:
                for i, entry in enumerate(merged):
                    if entry is not None and entry.id is None and entry.seq_num == d_entry.seq_num:
                        merged[i] = None
            continue
        if d_entry.id is not None:
            if d_entry.id in idx_by_id:
                merged[idx_by_id[d_entry.id]] = d_entry
            else:
                idx_by_id[d_entry.id] = len(merged)
                merged.append(d_entry)
        elif d_entry not in merged:
            merged.append(d_entry)

    active = [entry for entry in merged if entry is not None]
    return tuple(
        ann if ann.seq_num == idx else ann.model_copy(update={"seq_num": idx})
        for idx, ann in enumerate(active, start=1)
    )


def _prune_removed_items_sequence(
    items: Sequence[OdmItemData],
    *,
    filter_removed: bool,
) -> tuple[OdmItemData, ...]:
    """Prune ``Remove`` items and inline ``Remove`` item annotations when *filter_removed* is True."""
    if not filter_removed:
        return tuple(items)
    pruned: list[OdmItemData] = []
    for item in items:
        if item.transaction_type == "Remove":
            continue
        filtered_anns = (
            _merge_annotation_entries(item.annotations, (), filter_removed=True)
            if item.annotations
            else item.annotations
        )
        pruned.append(
            item
            if filtered_anns == item.annotations
            else item.model_copy(update={"annotations": filtered_anns})
        )
    return tuple(pruned)


def _merge_item_group_entry(
    prior_ig: OdmItemGroupData,
    delta_ig: OdmItemGroupData,
    *,
    filter_removed: bool = False,
) -> OdmItemGroupData:
    """Merge a matching delta ``OdmItemGroupData`` onto *prior_ig*, preserving omitted metadata."""
    return prior_ig.model_copy(
        update={
            "transaction_type": (
                delta_ig.transaction_type
                if delta_ig.transaction_type is not None
                else prior_ig.transaction_type
            ),
            "signature_id": (
                delta_ig.signature_id
                if delta_ig.signature_id is not None
                else prior_ig.signature_id
            ),
            "audit_record": (
                delta_ig.audit_record
                if delta_ig.audit_record is not None
                else prior_ig.audit_record
            ),
            "signature": (
                delta_ig.signature if delta_ig.signature is not None else prior_ig.signature
            ),
            "annotations": _merge_annotation_entries(
                prior_ig.annotations,
                delta_ig.annotations,
                filter_removed=filter_removed,
            ),
            "items": _prune_removed_items_sequence(
                delta_ig.items,
                filter_removed=filter_removed,
            ),
        }
    )


def _is_excluded_item_group(
    ig: OdmItemGroupData,
    excluded_ids: set[str],
    *,
    filter_removed: bool = False,
) -> bool:
    if filter_removed and ig.transaction_type == "Remove":
        return True
    rep = ig.item_group_repeat_key
    return rep is not None and rep.strip() in excluded_ids


def _prune_removed_items(
    ig: OdmItemGroupData,
    *,
    filter_removed: bool,
) -> OdmItemGroupData:
    if not filter_removed:
        return ig
    pruned_items = _prune_removed_items_sequence(ig.items, filter_removed=True)
    pruned_anns = (
        _merge_annotation_entries(ig.annotations, (), filter_removed=True)
        if ig.annotations
        else ig.annotations
    )
    if pruned_items == ig.items and pruned_anns == ig.annotations:
        return ig
    return ig.model_copy(update={"items": pruned_items, "annotations": pruned_anns})


def _apply_delta_item_groups(
    prior_kept: Sequence[OdmItemGroupData],
    delta_igs: Sequence[OdmItemGroupData],
    *,
    filter_removed: bool = False,
) -> tuple[OdmItemGroupData, ...]:
    """Apply delta item-group upserts and Snapshot removals onto *prior_kept*."""
    merged: list[OdmItemGroupData | None] = list(prior_kept)
    idx_by_key: dict[tuple[str, str | None], int] = {
        (ig.item_group_oid, ig.item_group_repeat_key): i
        for i, ig in enumerate(merged)
        if ig is not None
    }
    for d_ig in delta_igs:
        key = (d_ig.item_group_oid, d_ig.item_group_repeat_key)
        if filter_removed and d_ig.transaction_type == "Remove":
            existing_idx = idx_by_key.pop(key, None)
            if existing_idx is not None:
                merged[existing_idx] = None
            continue
        if key in idx_by_key:
            idx = idx_by_key[key]
            prior_match = merged[idx]
            if prior_match is not None:
                merged[idx] = _merge_item_group_entry(
                    prior_match, d_ig, filter_removed=filter_removed
                )
        else:
            idx_by_key[key] = len(merged)
            merged.append(_prune_removed_items(d_ig, filter_removed=filter_removed))
    return tuple(ig for ig in merged if ig is not None)


def _has_form_evidence(fd: OdmFormData) -> bool:
    return bool(
        fd.signature is not None
        or fd.signature_id is not None
        or fd.audit_record is not None
        or fd.annotations
    )


def _has_event_evidence(se: OdmStudyEventData) -> bool:
    return bool(
        se.signature is not None
        or se.signature_id is not None
        or se.audit_record is not None
        or se.annotations
    )


def _merge_item_group_lists(
    prior_igs: Sequence[OdmItemGroupData],
    delta_igs: Sequence[OdmItemGroupData],
    excluded_ids: set[str],
    *,
    filter_removed: bool = False,
) -> tuple[OdmItemGroupData, ...]:
    """Prune excluded prior item groups and upsert delta item groups in order."""
    prior_kept = [
        _prune_removed_items(ig, filter_removed=filter_removed)
        for ig in prior_igs
        if not _is_excluded_item_group(ig, excluded_ids, filter_removed=filter_removed)
    ]
    return _apply_delta_item_groups(prior_kept, delta_igs, filter_removed=filter_removed)


def _merge_form_lists(
    prior_forms: Sequence[OdmFormData],
    delta_forms: Sequence[OdmFormData],
    excluded_ids: set[str],
    *,
    filter_removed: bool = False,
) -> tuple[OdmFormData, ...]:
    """Merge ``OdmFormData`` sequences by ``(form_oid, form_repeat_key)``."""
    delta_by_key: dict[tuple[str, str | None], OdmFormData] = {
        (fd.form_oid, fd.form_repeat_key): fd for fd in delta_forms
    }
    merged: list[OdmFormData] = []
    handled_keys: set[tuple[str, str | None]] = set()

    for p_fd in prior_forms:
        if filter_removed and p_fd.transaction_type == "Remove":
            continue
        key = (p_fd.form_oid, p_fd.form_repeat_key)
        d_fd = delta_by_key.get(key)
        if d_fd is not None:
            handled_keys.add(key)
            if filter_removed and d_fd.transaction_type == "Remove":
                continue
            new_igs = _merge_item_group_lists(
                p_fd.item_groups, d_fd.item_groups, excluded_ids, filter_removed=filter_removed
            )
            new_anns = _merge_annotation_entries(
                p_fd.annotations, d_fd.annotations, filter_removed=filter_removed
            )
            updated_fd = p_fd.model_copy(
                update={
                    "transaction_type": (
                        d_fd.transaction_type
                        if d_fd.transaction_type is not None
                        else p_fd.transaction_type
                    ),
                    "signature_id": (
                        d_fd.signature_id if d_fd.signature_id is not None else p_fd.signature_id
                    ),
                    "audit_record": (
                        d_fd.audit_record if d_fd.audit_record is not None else p_fd.audit_record
                    ),
                    "signature": (d_fd.signature if d_fd.signature is not None else p_fd.signature),
                    "annotations": new_anns,
                    "item_groups": new_igs,
                }
            )
            had_content = bool(
                p_fd.item_groups or d_fd.item_groups or p_fd.annotations or d_fd.annotations
            )
            if (
                filter_removed
                and had_content
                and not new_igs
                and not _has_form_evidence(updated_fd)
            ):
                continue
            merged.append(updated_fd)
        else:
            pruned_igs = _merge_item_group_lists(
                p_fd.item_groups, (), excluded_ids, filter_removed=filter_removed
            )
            pruned_anns = (
                _merge_annotation_entries(p_fd.annotations, (), filter_removed=True)
                if filter_removed and p_fd.annotations
                else p_fd.annotations
            )
            if pruned_igs == p_fd.item_groups and pruned_anns == p_fd.annotations:
                merged.append(p_fd)
            else:
                updated_fd = p_fd.model_copy(
                    update={"item_groups": pruned_igs, "annotations": pruned_anns}
                )
                if pruned_igs or _has_form_evidence(updated_fd):
                    merged.append(updated_fd)

    for d_fd in delta_forms:
        key = (d_fd.form_oid, d_fd.form_repeat_key)
        if key in handled_keys:
            continue
        if not filter_removed:
            merged.append(d_fd)
            continue
        if d_fd.transaction_type == "Remove":
            continue
        sanitized_igs = _merge_item_group_lists((), d_fd.item_groups, set(), filter_removed=True)
        sanitized_anns = (
            _merge_annotation_entries((), d_fd.annotations, filter_removed=True)
            if d_fd.annotations
            else d_fd.annotations
        )
        if sanitized_igs == d_fd.item_groups and sanitized_anns == d_fd.annotations:
            merged.append(d_fd)
        else:
            updated_fd = d_fd.model_copy(
                update={"item_groups": sanitized_igs, "annotations": sanitized_anns}
            )
            if sanitized_igs or _has_form_evidence(updated_fd):
                merged.append(updated_fd)

    return tuple(merged)


def _merge_study_event_lists(
    prior_events: Sequence[OdmStudyEventData],
    delta_events: Sequence[OdmStudyEventData],
    excluded_ids: set[str],
    *,
    filter_removed: bool = False,
) -> tuple[OdmStudyEventData, ...]:
    """Merge ``OdmStudyEventData`` sequences by ``(study_event_oid, study_event_repeat_key)``."""
    delta_by_key: dict[tuple[str, str | None], OdmStudyEventData] = {
        (se.study_event_oid, se.study_event_repeat_key): se for se in delta_events
    }
    merged: list[OdmStudyEventData] = []
    handled_keys: set[tuple[str, str | None]] = set()

    for p_se in prior_events:
        if filter_removed and p_se.transaction_type == "Remove":
            continue
        key = (p_se.study_event_oid, p_se.study_event_repeat_key)
        d_se = delta_by_key.get(key)
        if d_se is not None:
            handled_keys.add(key)
            if filter_removed and d_se.transaction_type == "Remove":
                continue
            new_forms = _merge_form_lists(
                p_se.forms, d_se.forms, excluded_ids, filter_removed=filter_removed
            )
            new_anns = _merge_annotation_entries(
                p_se.annotations, d_se.annotations, filter_removed=filter_removed
            )
            updated_se = p_se.model_copy(
                update={
                    "transaction_type": (
                        d_se.transaction_type
                        if d_se.transaction_type is not None
                        else p_se.transaction_type
                    ),
                    "signature_id": (
                        d_se.signature_id if d_se.signature_id is not None else p_se.signature_id
                    ),
                    "audit_record": (
                        d_se.audit_record if d_se.audit_record is not None else p_se.audit_record
                    ),
                    "signature": (d_se.signature if d_se.signature is not None else p_se.signature),
                    "annotations": new_anns,
                    "forms": new_forms,
                }
            )
            had_content = bool(p_se.forms or d_se.forms or p_se.annotations or d_se.annotations)
            if (
                filter_removed
                and had_content
                and not new_forms
                and not _has_event_evidence(updated_se)
            ):
                continue
            merged.append(updated_se)
        else:
            pruned_forms = _merge_form_lists(
                p_se.forms, (), excluded_ids, filter_removed=filter_removed
            )
            pruned_anns = (
                _merge_annotation_entries(p_se.annotations, (), filter_removed=True)
                if filter_removed and p_se.annotations
                else p_se.annotations
            )
            if pruned_forms == p_se.forms and pruned_anns == p_se.annotations:
                merged.append(p_se)
            else:
                updated_se = p_se.model_copy(
                    update={"forms": pruned_forms, "annotations": pruned_anns}
                )
                if pruned_forms or _has_event_evidence(updated_se):
                    merged.append(updated_se)

    for d_se in delta_events:
        key = (d_se.study_event_oid, d_se.study_event_repeat_key)
        if key in handled_keys:
            continue
        if not filter_removed:
            merged.append(d_se)
            continue
        if d_se.transaction_type == "Remove":
            continue
        sanitized_forms = _merge_form_lists((), d_se.forms, set(), filter_removed=True)
        sanitized_anns = (
            _merge_annotation_entries((), d_se.annotations, filter_removed=True)
            if d_se.annotations
            else d_se.annotations
        )
        if sanitized_forms == d_se.forms and sanitized_anns == d_se.annotations:
            merged.append(d_se)
        else:
            updated_se = d_se.model_copy(
                update={"forms": sanitized_forms, "annotations": sanitized_anns}
            )
            if sanitized_forms or _has_event_evidence(updated_se):
                merged.append(updated_se)

    return tuple(merged)


def _merge_subject_lists(
    prior_subjects: Sequence[OdmSubjectData],
    delta_subjects: Sequence[OdmSubjectData],
    excluded_ids: set[str],
    *,
    filter_removed: bool = False,
) -> tuple[OdmSubjectData, ...]:
    """Merge ``OdmSubjectData`` sequences by ``subject_key``."""
    delta_by_key: dict[str, OdmSubjectData] = {s.subject_key: s for s in delta_subjects}
    merged: list[OdmSubjectData] = []
    handled_keys: set[str] = set()

    for p_subj in prior_subjects:
        if filter_removed and p_subj.transaction_type == "Remove":
            continue
        d_subj = delta_by_key.get(p_subj.subject_key)
        if d_subj is not None:
            handled_keys.add(p_subj.subject_key)
            if filter_removed and d_subj.transaction_type == "Remove":
                continue
            new_events = _merge_study_event_lists(
                p_subj.study_events,
                d_subj.study_events,
                excluded_ids,
                filter_removed=filter_removed,
            )
            new_forms = _merge_form_lists(
                p_subj.forms, d_subj.forms, excluded_ids, filter_removed=filter_removed
            )
            merged.append(
                p_subj.model_copy(
                    update={
                        "transaction_type": (
                            d_subj.transaction_type
                            if d_subj.transaction_type is not None
                            else p_subj.transaction_type
                        ),
                        "investigator_user_oid": (
                            d_subj.investigator_user_oid
                            if d_subj.investigator_user_oid is not None
                            else p_subj.investigator_user_oid
                        ),
                        "site_location_oid": (
                            d_subj.site_location_oid
                            if d_subj.site_location_oid is not None
                            else p_subj.site_location_oid
                        ),
                        "signature_id": (
                            d_subj.signature_id
                            if d_subj.signature_id is not None
                            else p_subj.signature_id
                        ),
                        "audit_record": (
                            d_subj.audit_record
                            if d_subj.audit_record is not None
                            else p_subj.audit_record
                        ),
                        "signature": (
                            d_subj.signature if d_subj.signature is not None else p_subj.signature
                        ),
                        "annotations": _merge_annotation_entries(
                            p_subj.annotations,
                            d_subj.annotations,
                            filter_removed=filter_removed,
                        ),
                        "study_events": new_events,
                        "forms": new_forms,
                    }
                )
            )
        else:
            pruned_events = _merge_study_event_lists(
                p_subj.study_events, (), excluded_ids, filter_removed=filter_removed
            )
            pruned_forms = _merge_form_lists(
                p_subj.forms, (), excluded_ids, filter_removed=filter_removed
            )
            pruned_anns = (
                _merge_annotation_entries(p_subj.annotations, (), filter_removed=True)
                if filter_removed and p_subj.annotations
                else p_subj.annotations
            )
            if (
                pruned_events == p_subj.study_events
                and pruned_forms == p_subj.forms
                and pruned_anns == p_subj.annotations
            ):
                merged.append(p_subj)
            else:
                merged.append(
                    p_subj.model_copy(
                        update={
                            "study_events": pruned_events,
                            "forms": pruned_forms,
                            "annotations": pruned_anns,
                        }
                    )
                )

    for d_subj in delta_subjects:
        if d_subj.subject_key in handled_keys:
            continue
        if not filter_removed:
            merged.append(d_subj)
            continue
        if d_subj.transaction_type == "Remove":
            continue
        sanitized_events = _merge_study_event_lists(
            (), d_subj.study_events, set(), filter_removed=True
        )
        sanitized_forms = _merge_form_lists((), d_subj.forms, set(), filter_removed=True)
        sanitized_anns = (
            _merge_annotation_entries((), d_subj.annotations, filter_removed=True)
            if d_subj.annotations
            else d_subj.annotations
        )
        if (
            sanitized_events == d_subj.study_events
            and sanitized_forms == d_subj.forms
            and sanitized_anns == d_subj.annotations
        ):
            merged.append(d_subj)
        else:
            merged.append(
                d_subj.model_copy(
                    update={
                        "study_events": sanitized_events,
                        "forms": sanitized_forms,
                        "annotations": sanitized_anns,
                    }
                )
            )

    return tuple(merged)


def _merge_clinical_data(
    prior_clinical: Sequence[OdmClinicalData],
    delta_clinical: Sequence[OdmClinicalData],
    excluded_ids: set[str],
    *,
    filter_removed: bool = False,
) -> tuple[OdmClinicalData, ...]:
    """Merge ``OdmClinicalData`` containers by ``(study_oid, metadata_version_oid)``."""
    delta_by_key: dict[tuple[str, str], OdmClinicalData] = {
        (cd.study_oid, cd.metadata_version_oid): cd for cd in delta_clinical
    }
    merged: list[OdmClinicalData] = []
    handled_keys: set[tuple[str, str]] = set()

    for p_cd in prior_clinical:
        key = (p_cd.study_oid, p_cd.metadata_version_oid)
        d_cd = delta_by_key.get(key)
        if d_cd is not None:
            handled_keys.add(key)
            merged.append(
                p_cd.model_copy(
                    update={
                        "subjects": _merge_subject_lists(
                            p_cd.subjects,
                            d_cd.subjects,
                            excluded_ids,
                            filter_removed=filter_removed,
                        ),
                        "audit_records": _merge_pool_entries(
                            p_cd.audit_records, d_cd.audit_records
                        ),
                        "signatures": _merge_pool_entries(p_cd.signatures, d_cd.signatures),
                        "annotations": _merge_annotation_entries(
                            p_cd.annotations,
                            d_cd.annotations,
                            filter_removed=filter_removed,
                        ),
                    }
                )
            )
        else:
            pruned_subjects = _merge_subject_lists(
                p_cd.subjects, (), excluded_ids, filter_removed=filter_removed
            )
            pruned_anns = (
                _merge_annotation_entries(p_cd.annotations, (), filter_removed=True)
                if filter_removed and p_cd.annotations
                else p_cd.annotations
            )
            if pruned_subjects == p_cd.subjects and pruned_anns == p_cd.annotations:
                merged.append(p_cd)
            else:
                merged.append(
                    p_cd.model_copy(
                        update={"subjects": pruned_subjects, "annotations": pruned_anns}
                    )
                )

    for d_cd in delta_clinical:
        key = (d_cd.study_oid, d_cd.metadata_version_oid)
        if key in handled_keys:
            continue
        if not filter_removed:
            merged.append(d_cd)
            continue
        sanitized_subjects = _merge_subject_lists((), d_cd.subjects, set(), filter_removed=True)
        sanitized_anns = (
            _merge_annotation_entries((), d_cd.annotations, filter_removed=True)
            if d_cd.annotations
            else d_cd.annotations
        )
        if sanitized_subjects == d_cd.subjects and sanitized_anns == d_cd.annotations:
            merged.append(d_cd)
        else:
            merged.append(
                d_cd.model_copy(
                    update={"subjects": sanitized_subjects, "annotations": sanitized_anns}
                )
            )

    return tuple(merged)


def _collect_form_item_group_oids(archive: OdmArchive) -> set[str]:
    """Return all ``ItemGroupOID`` values corresponding to study forms in *archive*."""
    oids: set[str] = set()
    dds = [archive.data_dictionary, *(m.data_dictionary for m in archive.metadata_versions)]
    for dd in dds:
        for form in dd.forms:
            if form.formKey:
                oids.add(f"IG.{form.formKey}")
                oids.add(f"IG_{form.formKey}")
            preserved_ig = form.extraAttributes.get("itemGroupOID")
            if isinstance(preserved_ig, str) and preserved_ig.strip():
                oids.add(preserved_ig.strip())
            for ig in form.itemGroups:
                if ig.oid:
                    oids.add(ig.oid)
    return oids


def _merge_reference_data(
    prior_refs: Sequence[OdmReferenceData],
    delta_refs: Sequence[OdmReferenceData],
    excluded_ids: set[str],
    *,
    form_ig_oids: set[str],
    filter_removed: bool = False,
) -> tuple[OdmReferenceData, ...]:
    """Merge ``OdmReferenceData`` containers by ``(study_oid, metadata_version_oid)``."""
    delta_by_key: dict[tuple[str, str], OdmReferenceData] = {
        (ref.study_oid, ref.metadata_version_oid): ref for ref in delta_refs
    }
    merged: list[OdmReferenceData] = []
    handled_keys: set[tuple[str, str]] = set()

    def _merge_ref_igs(
        p_igs: Sequence[OdmItemGroupData],
        d_igs: Sequence[OdmItemGroupData],
    ) -> tuple[OdmItemGroupData, ...]:
        kept: list[OdmItemGroupData] = []
        for ig in p_igs:
            if filter_removed and ig.transaction_type == "Remove":
                continue
            if ig.item_group_oid in form_ig_oids and _is_excluded_item_group(
                ig, excluded_ids, filter_removed=filter_removed
            ):
                continue
            kept.append(_prune_removed_items(ig, filter_removed=filter_removed))
        return _apply_delta_item_groups(kept, d_igs, filter_removed=filter_removed)

    for p_ref in prior_refs:
        key = (p_ref.study_oid, p_ref.metadata_version_oid)
        d_ref = delta_by_key.get(key)
        if d_ref is not None:
            handled_keys.add(key)
            merged.append(
                p_ref.model_copy(
                    update={
                        "item_groups": _merge_ref_igs(p_ref.item_groups, d_ref.item_groups),
                        "audit_records": _merge_pool_entries(
                            p_ref.audit_records, d_ref.audit_records
                        ),
                        "signatures": _merge_pool_entries(p_ref.signatures, d_ref.signatures),
                        "annotations": _merge_annotation_entries(
                            p_ref.annotations,
                            d_ref.annotations,
                            filter_removed=filter_removed,
                        ),
                    }
                )
            )
        else:
            pruned_igs = _merge_ref_igs(p_ref.item_groups, ())
            pruned_anns = (
                _merge_annotation_entries(p_ref.annotations, (), filter_removed=True)
                if filter_removed and p_ref.annotations
                else p_ref.annotations
            )
            if pruned_igs == p_ref.item_groups and pruned_anns == p_ref.annotations:
                merged.append(p_ref)
            else:
                updated_ref = p_ref.model_copy(
                    update={"item_groups": pruned_igs, "annotations": pruned_anns}
                )
                if (
                    pruned_igs
                    or updated_ref.audit_records
                    or updated_ref.signatures
                    or updated_ref.annotations
                ):
                    merged.append(updated_ref)

    for d_ref in delta_refs:
        key = (d_ref.study_oid, d_ref.metadata_version_oid)
        if key in handled_keys:
            continue
        if not filter_removed:
            merged.append(d_ref)
            continue
        sanitized_igs = _merge_ref_igs((), d_ref.item_groups)
        sanitized_anns = (
            _merge_annotation_entries((), d_ref.annotations, filter_removed=True)
            if d_ref.annotations
            else d_ref.annotations
        )
        if sanitized_igs == d_ref.item_groups and sanitized_anns == d_ref.annotations:
            merged.append(d_ref)
        else:
            updated_ref = d_ref.model_copy(
                update={"item_groups": sanitized_igs, "annotations": sanitized_anns}
            )
            if (
                sanitized_igs
                or updated_ref.audit_records
                or updated_ref.signatures
                or updated_ref.annotations
            ):
                merged.append(updated_ref)

    return tuple(merged)


def merge_odm_archives(
    prior_archive: OdmArchive,
    delta_archive: OdmArchive,
    exclude_record_ids: Collection[str] = (),
) -> OdmArchive:
    """Immutably merge *delta_archive* into *prior_archive* at the typed model level.

    Untouched clinical, administrative, reference, signature, measurement unit,
    repeat key, and historical ``MetaDataVersion`` structures from *prior_archive*
    are preserved verbatim while pruning any ``OdmItemGroupData`` whose
    ``item_group_repeat_key`` matches *exclude_record_ids*.
    """
    excluded_ids = {str(rid).strip() for rid in exclude_record_ids if str(rid).strip()}
    effective_file_type = delta_archive.file_type or prior_archive.file_type
    filter_removed = effective_file_type == "Snapshot"

    merged_dd, merged_mdvs, active_mdv_oid, active_mdv_name = _merge_metadata_versions(
        prior_archive, delta_archive
    )
    merged_admin = _merge_admin_data(prior_archive.admin_data, delta_archive.admin_data)
    merged_clinical = _merge_clinical_data(
        prior_archive.clinical_data,
        delta_archive.clinical_data,
        excluded_ids,
        filter_removed=filter_removed,
    )
    form_ig_oids = _collect_form_item_group_oids(prior_archive) | _collect_form_item_group_oids(
        delta_archive
    )
    merged_ref = _merge_reference_data(
        prior_archive.reference_data,
        delta_archive.reference_data,
        excluded_ids,
        form_ig_oids=form_ig_oids,
        filter_removed=filter_removed,
    )

    warnings_out: list[str] = list(prior_archive.validation_warnings)
    for w in delta_archive.validation_warnings:
        if w not in warnings_out:
            warnings_out.append(w)

    return prior_archive.model_copy(
        update={
            "file_oid": delta_archive.file_oid or prior_archive.file_oid,
            "file_type": delta_archive.file_type or prior_archive.file_type,
            "odm_version": delta_archive.odm_version or prior_archive.odm_version,
            "creation_datetime": (
                delta_archive.creation_datetime or prior_archive.creation_datetime
            ),
            "as_of_datetime": (
                delta_archive.as_of_datetime
                if delta_archive.as_of_datetime is not None
                else prior_archive.as_of_datetime
            ),
            "originator": (
                delta_archive.originator
                if delta_archive.originator is not None
                else prior_archive.originator
            ),
            "source_system": (
                delta_archive.source_system
                if delta_archive.source_system is not None
                else prior_archive.source_system
            ),
            "source_system_version": (
                delta_archive.source_system_version
                if delta_archive.source_system_version is not None
                else prior_archive.source_system_version
            ),
            "description": (
                delta_archive.description
                if delta_archive.description is not None
                else prior_archive.description
            ),
            "metadata_version_oid": active_mdv_oid,
            "metadata_version_name": active_mdv_name,
            "data_dictionary": merged_dd,
            "metadata_versions": merged_mdvs,
            "admin_data": merged_admin,
            "reference_data": merged_ref,
            "clinical_data": merged_clinical,
            "validation_warnings": tuple(warnings_out),
        }
    )


def _infer_dataset_json_type_from_variable_type(var_type: str | None) -> DatasetJsonItemType:
    if var_type is None:
        return "string"
    raw_clean = str(var_type).strip().lower()
    if raw_clean == "decimal":
        return "decimal"
    if raw_clean == "double":
        return "double"
    if raw_clean == "uri":
        return "URI"
    vt = (normalize_variable_type(var_type) or "").lower()
    if vt == "integer":
        return "integer"
    if vt == "float":
        return "float"
    if vt == "decimal":
        return "decimal"
    if vt == "boolean":
        return "boolean"
    if vt in {"date", "date dmy"}:
        return "date"
    if vt in {"datetime", "datetime dmy"}:
        return "datetime"
    if vt == "time":
        return "time"
    if vt == "file":
        return "URI"
    return "string"


def _infer_dataset_json_date_order_from_variable_type(
    var_type: str | None,
) -> Literal["MDY", "DMY"]:
    if var_type is None:
        return "MDY"
    vt = (normalize_variable_type(var_type) or "").lower()
    if vt in {"date dmy", "datetime dmy"}:
        return "DMY"
    return "MDY"


def _infer_dataset_json_type_from_values(values: Sequence[Any]) -> DatasetJsonItemType:
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "string"
    if all(isinstance(v, bool) for v in non_null):
        return "boolean"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "integer"
    if all(isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) for v in non_null):
        return "float"
    return "string"


def _normalize_dataset_json_date(
    val: Any,
    *,
    date_order: Literal["MDY", "DMY"] = "MDY",
    allow_datetime_truncation: bool = True,
) -> str | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, datetime):
        if not allow_datetime_truncation:
            return None
        dt_utc = val.astimezone(UTC) if val.tzinfo is not None else val
        return dt_utc.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if re.fullmatch(r"\d{1,2}-\d{1,2}-\d{4}", s):
        first_i, second_i, yr_i = (int(part) for part in s.split("-"))
        mo_i, day_i = (second_i, first_i) if date_order == "DMY" else (first_i, second_i)
        try:
            return date(yr_i, mo_i, day_i).isoformat()
        except ValueError:
            return None
    norm = normalize_iso_date(s, date_order=date_order)
    if isinstance(norm, str) and _DATASET_JSON_ISO_DATE_RE.fullmatch(norm):
        try:
            date.fromisoformat(norm)
            return norm
        except ValueError:
            return None
    m_mdy_dt = _MDY_OR_YMD_DT_RE.fullmatch(s)
    if m_mdy_dt:
        if not allow_datetime_truncation:
            return None
        first_s, second_s, yr_s, _, _ = m_mdy_dt.groups()
        mo_s, day_s = (second_s, first_s) if date_order == "DMY" else (first_s, second_s)
        try:
            return date(int(yr_s), int(mo_s), int(day_s)).isoformat()
        except ValueError:
            return None
    m_iso_dt = _ISO_DT_CANDIDATE_RE.fullmatch(s)
    if m_iso_dt:
        if not allow_datetime_truncation:
            return None
        try:
            return date.fromisoformat(m_iso_dt.group(1)).isoformat()
        except ValueError:
            return None
    return None


def _normalize_dataset_json_time(val: Any) -> str | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, datetime):
        dt_ref = val.astimezone(UTC) if val.tzinfo is not None else val
        return dt_ref.strftime("%H:%M:%S")
    if isinstance(val, time):
        if val.tzinfo is not None:
            return val.isoformat()
        return val.strftime("%H:%M:%S") if val.microsecond == 0 else val.isoformat()
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    m_short = _SHORT_TIME_RE.fullmatch(s)
    if m_short:
        hh_s, mm_s, ss_s, frac_s, tz_s = m_short.groups()
        tz_norm = ""
        if tz_s:
            tz_norm = "Z" if tz_s == "Z" else _normalize_tz_suffix(tz_s)
        candidate = f"{int(hh_s):02d}:{mm_s}:{ss_s or '00'}{frac_s or ''}{tz_norm}"
        try:
            time.fromisoformat(candidate)
            return candidate
        except ValueError:
            return None
    for fmt in ("%I:%M %p", "%I:%M:%S %p"):
        try:
            parsed_t = datetime.strptime(s.upper(), fmt).time()
            return parsed_t.strftime("%H:%M:%S")
        except ValueError:
            continue
    return None


def _try_coerce_dataset_json_cell(
    val: Any,
    target_type: DatasetJsonItemType,
    *,
    date_order: Literal["MDY", "DMY"] = "MDY",
    allow_datetime_truncation: bool = True,
) -> tuple[DatasetJsonScalar, bool]:
    """Attempt to coerce *val* to *target_type*, returning ``(coerced_value, succeeded)``."""
    if val is None:
        return None, True
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None, True
    if isinstance(val, Decimal) and (val.is_nan() or val.is_infinite()):
        return None, True
    if val == MASKED_SENTINEL:
        if target_type == "string":
            return MASKED_SENTINEL, True
        return None, False

    if target_type != "string" and isinstance(val, str) and not val.strip():
        return None, True

    if target_type == "boolean":
        if isinstance(val, bool):
            return val, True
        if isinstance(val, int) and val in (0, 1):
            return bool(val), True
        low = str(val).strip().lower()
        if low in {"true", "1", "yes", "y"}:
            return True, True
        if low in {"false", "0", "no", "n"}:
            return False, True
        return None, False

    if target_type == "integer":
        if isinstance(val, bool):
            return int(val), True
        if isinstance(val, int):
            return val, True
        if isinstance(val, float):
            if val.is_integer():
                return int(val), True
            return None, False
        if isinstance(val, Decimal):
            if val == val.to_integral_value():
                return int(val), True
            return None, False
        if isinstance(val, str):
            s_num = val.strip()
            try:
                return int(s_num), True
            except ValueError:
                try:
                    dec_val = Decimal(s_num)
                except Exception:
                    return None, False
                if dec_val.is_finite() and dec_val == dec_val.to_integral_value():
                    return int(dec_val), True
                return None, False
        return None, False

    if target_type in {"float", "double"}:
        if isinstance(val, bool):
            return float(int(val)), True
        if isinstance(val, (int, float)):
            f_val = float(val)
            if math.isnan(f_val) or math.isinf(f_val):
                return None, False
            return f_val, True
        if isinstance(val, Decimal):
            f_val = float(val)
            if math.isnan(f_val) or math.isinf(f_val):
                return None, False
            return f_val, True
        if isinstance(val, str):
            try:
                f_val = float(val.strip())
            except ValueError:
                return None, False
            if math.isnan(f_val) or math.isinf(f_val):
                return None, False
            return f_val, True
        return None, False

    if target_type == "decimal":
        if isinstance(val, bool):
            return str(int(val)), True
        if isinstance(val, int):
            return str(val), True
        if isinstance(val, Decimal):
            if not val.is_finite():
                return None, False
            return format(val, "f"), True
        if isinstance(val, float):
            if math.isnan(val) or math.isinf(val):
                return None, False
            return format(Decimal(str(val)), "f"), True
        if isinstance(val, str):
            s_dec = val.strip()
            if not _DATASET_JSON_DECIMAL_RE.fullmatch(s_dec):
                return None, False
            try:
                dec = Decimal(s_dec)
            except Exception:
                return None, False
            if not dec.is_finite():
                return None, False
            return (format(dec, "f") if ("e" in s_dec or "E" in s_dec) else s_dec), True
        return None, False

    if target_type == "date":
        norm_d = _normalize_dataset_json_date(
            val,
            date_order=date_order,
            allow_datetime_truncation=allow_datetime_truncation,
        )
        return (norm_d, True) if norm_d is not None else (None, False)

    if target_type == "datetime":
        norm_dt = _parse_utc_odm_datetime(val, date_order=date_order)
        return (norm_dt, True) if norm_dt is not None else (None, False)

    if target_type == "time":
        norm_t = _normalize_dataset_json_time(val)
        return (norm_t, True) if norm_t is not None else (None, False)

    if target_type == "URI":
        if isinstance(val, Path):
            uri_s = val.as_posix().strip()
        elif isinstance(val, str):
            uri_s = val.strip()
        else:
            return None, False
        if not uri_s or any(ch.isspace() for ch in uri_s):
            return None, False
        return uri_s, True

    # target_type == "string"
    if isinstance(val, datetime):
        return normalize_odm_datetime(val), True
    if isinstance(val, date):
        return val.isoformat(), True
    if isinstance(val, time):
        return (val.strftime("%H:%M:%S") if val.microsecond == 0 else val.isoformat()), True
    if isinstance(val, (dict, list, tuple)):
        return json.dumps(val, sort_keys=True, ensure_ascii=False, default=str), True
    return str(val), True


def _coerce_dataset_json_cell(
    val: Any,
    target_type: DatasetJsonItemType,
    *,
    date_order: Literal["MDY", "DMY"] = "MDY",
) -> DatasetJsonScalar:
    """Coerce a cell scalar to match the declared Dataset-JSON column ``dataType``."""
    coerced, ok = _try_coerce_dataset_json_cell(val, target_type, date_order=date_order)
    return coerced if ok else None


def build_dataset_json_bundle(
    study_key: str,
    *,
    records: Iterable[Any] = (),
    forms: Sequence[Any] = (),
    variables: Sequence[Any] = (),
    visits: Iterable[Any] = (),
    data_dictionary: DataDictionary | None = None,
    as_sdtm: bool | None = None,
    sdtm_domain: str | None = None,
    form_key: str | None = None,
    use_labels_as_columns: bool = False,
    variable_whitelist: Collection[str] | None = None,
    form_whitelist: Collection[int] | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool = False,
    include_deleted: bool = False,
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    enrichment_pipeline: Any = _UNSET_PIPELINE,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    source_system_version: str | None = None,
    seq_counters: dict[str, int] | None = None,
    domain_seq_counters: dict[str, dict[str, int]] | None = None,
    seq_overrides: Mapping[str, int] | None = None,
    lineage_out: dict[str, dict[str, Any]] | None = None,
) -> DatasetJsonBundle:
    """Build a multi-dataset :class:`DatasetJsonBundle` of flat CDISC Dataset-JSON v1.1 envelopes."""
    if enrichment_pipeline is _UNSET_PIPELINE:
        from imednet.integrations.enrichment import resolve_enrichment_pipeline

        effective_pipeline = resolve_enrichment_pipeline(study_key)
    else:
        effective_pipeline = enrichment_pipeline

    merged_phi_keys: set[str] = set(custom_phi_keys or ())
    pipe_phi = getattr(effective_pipeline, "phi_keys", None)
    if isinstance(pipe_phi, Iterable) and not isinstance(pipe_phi, (str, bytes)):
        merged_phi_keys.update(str(k) for k in pipe_phi if k)
    merged_phi_keys.update(
        _collect_cdisc_identifier_phi_keys(
            data_dictionary=data_dictionary,
            variables=variables,
        )
    )
    effective_phi_keys: Collection[str] | None = merged_phi_keys or None
    reg = build_study_sensitivity_registry(effective_phi_keys)

    effective_sdtm = bool(sdtm_domain) if as_sdtm is None else bool(as_sdtm)
    canonical_naming_conv = normalize_naming_convention(naming_convention)
    allowed_form_ids = set(form_whitelist) if form_whitelist is not None else None
    allowed_vars = set(variable_whitelist) if variable_whitelist is not None else None
    target_form_key = form_key.strip() if isinstance(form_key, str) and form_key.strip() else None

    dd_extra_by_form_var: dict[tuple[str, str], dict[str, Any]] = {}
    if data_dictionary is not None:
        if not forms:
            forms = list(data_dictionary.forms)
        dd_vars: list[Any] = []
        for df in data_dictionary.forms:
            for dv in df.variables:
                extra_copy = (
                    dict(dv.extraAttributes) if isinstance(dv.extraAttributes, Mapping) else {}
                )
                dd_extra_by_form_var[(df.formKey, dv.variableName)] = extra_copy
                if not variables:
                    dd_vars.append(
                        {
                            "variableName": dv.variableName,
                            "label": dv.label,
                            "variableType": dv.variableType,
                            "sequence": dv.sequence,
                            "formKey": df.formKey,
                            "formId": df.formId,
                            "itemOID": extra_copy.get("itemOID"),
                            "targetDataType": extra_copy.get("targetDataType"),
                            "extraAttributes": extra_copy,
                        }
                    )
        if not variables:
            variables = dd_vars

    visit_meta_by_id: dict[int, tuple[Any, Any]] = {}
    for vis in visits:
        vid = _attr_or_key(vis, "visit_id", "visitId")
        if isinstance(vid, int) and not isinstance(vid, bool):
            visit_meta_by_id[vid] = (
                _attr_or_key(vis, "interval_id", "intervalId"),
                _attr_or_key(vis, "interval_name", "intervalName"),
            )

    filtered_records: list[Any] = []
    timestamp_candidates: list[Any] = []
    for rec in records:
        if not include_deleted and bool(_attr_or_key(rec, "deleted")):
            continue
        rfid = _attr_or_key(rec, "form_id", "formId")
        if allowed_form_ids is not None and rfid not in allowed_form_ids:
            continue
        norm_rec = rec
        rvid = _attr_or_key(norm_rec, "visit_id", "visitId")
        if (
            isinstance(rvid, int)
            and rvid in visit_meta_by_id
            and _attr_or_key(norm_rec, "interval_name", "intervalName") is None
            and hasattr(norm_rec, "model_copy")
        ):
            iv_id, iv_name = visit_meta_by_id[rvid]
            updates: dict[str, Any] = {}
            if iv_id is not None and getattr(norm_rec, "interval_id", None) is None:
                updates["interval_id"] = iv_id
            if iv_name is not None:
                updates["interval_name"] = iv_name
            if updates:
                norm_rec = norm_rec.model_copy(update=updates)
        filtered_records.append(norm_rec)
        timestamp_candidates.append(_attr_or_key(norm_rec, "date_modified", "dateModified"))
        timestamp_candidates.append(_attr_or_key(norm_rec, "date_created", "dateCreated"))

    resolved_creation_dt = (
        normalize_odm_datetime(creation_datetime, strict=True)
        if creation_datetime is not None
        else _collect_max_snapshot_datetime(timestamp_candidates)
    )
    src_system = DatasetJsonSourceSystem(
        name="imednet",
        version=source_system_version or _resolve_toolkit_version(),
    )

    form_name_by_key: dict[str, str] = {}
    form_key_by_id: dict[int, str] = {}
    form_obj_by_key: dict[str, Any] = {}
    form_ig_oid_by_key: dict[str, str] = {}
    for raw_f in forms:
        fk = _attr_or_key(raw_f, "form_key", "formKey")
        fid = _attr_or_key(raw_f, "form_id", "formId")
        fname = _attr_or_key(raw_f, "form_name", "formName")
        f_extra = _attr_or_key(raw_f, "extraAttributes", "extra_attributes")
        if fk:
            fk_s = str(fk).strip()
            form_obj_by_key[fk_s] = raw_f
            form_name_by_key[fk_s] = str(fname).strip() if fname else fk_s
            if isinstance(f_extra, Mapping):
                pres_ig = f_extra.get("itemGroupOID")
                if isinstance(pres_ig, str) and pres_ig.strip():
                    form_ig_oid_by_key[fk_s] = pres_ig.strip()
            if isinstance(fid, int) and not isinstance(fid, bool):
                form_key_by_id[fid] = fk_s

    var_meta_by_form: dict[
        str,
        dict[
            str,
            tuple[
                str,
                DatasetJsonItemType,
                int | None,
                str | None,
                DatasetJsonTargetDataType | None,
                Literal["MDY", "DMY"],
            ],
        ],
    ] = {}
    global_var_meta: dict[
        str,
        tuple[
            str,
            DatasetJsonItemType,
            int | None,
            str | None,
            DatasetJsonTargetDataType | None,
            Literal["MDY", "DMY"],
        ],
    ] = {}
    for raw_v in variables:
        vn = _attr_or_key(raw_v, "variable_name", "variableName", "name")
        if not vn:
            continue
        vn_s = str(vn).strip()
        vlbl = str(_attr_or_key(raw_v, "label", "description") or vn_s)
        vfk = _attr_or_key(raw_v, "form_key", "formKey")
        vfid = _attr_or_key(raw_v, "form_id", "formId")
        fk_resolved = (
            str(vfk).strip()
            if vfk
            else (form_key_by_id.get(vfid) if isinstance(vfid, int) else None)
        )
        v_extra_raw = _attr_or_key(raw_v, "extraAttributes", "extra_attributes")
        v_extra: dict[str, Any] = dict(v_extra_raw) if isinstance(v_extra_raw, Mapping) else {}
        if fk_resolved and (fk_resolved, vn_s) in dd_extra_by_form_var:
            for ek, ev in dd_extra_by_form_var[(fk_resolved, vn_s)].items():
                v_extra.setdefault(ek, ev)

        raw_vtype = _attr_or_key(raw_v, "variable_type", "variableType")
        vtype = _infer_dataset_json_type_from_variable_type(raw_vtype)
        vdate_order = _infer_dataset_json_date_order_from_variable_type(raw_vtype)
        odm_dt_hint = (
            str(v_extra.get("odmDataType") or v_extra.get("dataType") or "").strip().lower()
        )
        if odm_dt_hint == "decimal" and vtype == "float":
            vtype = "decimal"
        elif odm_dt_hint == "double" and vtype == "float":
            vtype = "double"

        vseq_raw = _attr_or_key(raw_v, "sequence", "order")
        vseq = (
            int(vseq_raw) if isinstance(vseq_raw, int) and not isinstance(vseq_raw, bool) else None
        )
        raw_item_oid = _attr_or_key(raw_v, "itemOID", "item_oid")
        if raw_item_oid is None:
            raw_item_oid = v_extra.get("itemOID")
        pres_item_oid = (
            str(raw_item_oid).strip()
            if isinstance(raw_item_oid, str) and raw_item_oid.strip()
            else None
        )
        raw_target_dt = _attr_or_key(raw_v, "targetDataType", "target_data_type")
        if raw_target_dt is None:
            raw_target_dt = v_extra.get("targetDataType") or v_extra.get("target_data_type")
        pres_target_dt: DatasetJsonTargetDataType | None = None
        if isinstance(raw_target_dt, str) and raw_target_dt.strip().lower() in {
            "integer",
            "decimal",
        }:
            pres_target_dt = cast(DatasetJsonTargetDataType, raw_target_dt.strip().lower())
        info = (vlbl, vtype, vseq, pres_item_oid, pres_target_dt, vdate_order)
        global_var_meta.setdefault(vn_s, info)
        if fk_resolved:
            var_meta_by_form.setdefault(fk_resolved, {})[vn_s] = info

    datasets: dict[str, DatasetJsonEnvelope] = {}

    if effective_sdtm:
        study_cfg = getattr(effective_pipeline, "config", None)
        form_domain_map = build_form_sdtm_domain_map(
            forms,
            study_config=study_cfg,
            study_key=study_key,
        )

        def _resolve_record_sdtm_domain(rec_item: Any, *, default_dom: str) -> str:
            rfk_v = _attr_or_key(rec_item, "form_key", "formKey")
            rfid_v = _attr_or_key(rec_item, "form_id", "formId")
            fk_cand = (
                str(rfk_v).strip()
                if rfk_v
                else (form_key_by_id.get(rfid_v, "") if isinstance(rfid_v, int) else "")
            )
            form_ref = form_obj_by_key.get(fk_cand)
            if form_ref is None and (fk_cand or rfid_v is not None):
                form_ref = {
                    "formKey": fk_cand or None,
                    "formId": rfid_v,
                    "formName": form_name_by_key.get(fk_cand),
                }
            if form_ref is None:
                return default_dom
            resolved_dom = resolve_form_sdtm_domain(
                form_ref,
                study_config=study_cfg,
                study_key=study_key,
                form_domain_map=form_domain_map,
                fallback="",
            )
            if resolved_dom:
                return resolved_dom
            return make_oid_slug(fk_cand, default_dom).upper() if fk_cand else default_dom

        target_domains: list[str] = []
        records_by_domain: dict[str, list[Any]] = {}
        if sdtm_domain:
            dom_code = resolve_sdtm_domain(sdtm_domain) or sdtm_domain.strip().upper()
            target_domains.append(dom_code)
            for rec in filtered_records:
                if target_form_key is not None:
                    rfk_chk = _attr_or_key(rec, "form_key", "formKey")
                    rfid_chk = _attr_or_key(rec, "form_id", "formId")
                    rec_fk = (
                        str(rfk_chk).strip()
                        if rfk_chk
                        else (form_key_by_id.get(rfid_chk) if isinstance(rfid_chk, int) else None)
                    )
                    if rec_fk != target_form_key:
                        continue
                rec_dom = _resolve_record_sdtm_domain(rec, default_dom="")
                if not rec_dom or rec_dom == dom_code:
                    records_by_domain.setdefault(dom_code, []).append(rec)
        else:
            for rec in filtered_records:
                if target_form_key is not None:
                    rfk_chk = _attr_or_key(rec, "form_key", "formKey")
                    rfid_chk = _attr_or_key(rec, "form_id", "formId")
                    rec_fk = (
                        str(rfk_chk).strip()
                        if rfk_chk
                        else (form_key_by_id.get(rfid_chk) if isinstance(rfid_chk, int) else None)
                    )
                    if rec_fk != target_form_key:
                        continue
                dom_code = _resolve_record_sdtm_domain(rec, default_dom="DM")
                records_by_domain.setdefault(dom_code, []).append(rec)
            target_domains = sorted(records_by_domain)
            if not target_domains:
                for fk_s, raw_f in sorted(form_obj_by_key.items()):
                    if target_form_key is not None and fk_s != target_form_key:
                        continue
                    f_id_val = _attr_or_key(raw_f, "form_id", "formId")
                    if (
                        allowed_form_ids is not None
                        and isinstance(f_id_val, int)
                        and not isinstance(f_id_val, bool)
                        and f_id_val not in allowed_form_ids
                    ):
                        continue
                    dom_code = (
                        resolve_form_sdtm_domain(
                            raw_f,
                            study_config=study_cfg,
                            study_key=study_key,
                            form_domain_map=form_domain_map,
                            fallback="",
                        )
                        or make_oid_slug(fk_s, "DM").upper()
                    )
                    if dom_code not in target_domains:
                        target_domains.append(dom_code)
                if not target_domains:
                    target_domains = ["DM"]

        global_var_labels: dict[str, str] | None = (
            {vn: info[0] for vn, info in global_var_meta.items() if info[0]}
            if global_var_meta
            else None
        )
        global_var_labels_lower: dict[str, str] = (
            {vn.lower(): lbl for vn, lbl in global_var_labels.items()} if global_var_labels else {}
        )
        var_labels_by_form: dict[str, dict[str, str]] | None = (
            {
                fk: {vn: info[0] for vn, info in fmeta.items() if info[0]}
                for fk, fmeta in var_meta_by_form.items()
                if fmeta
            }
            if var_meta_by_form
            else None
        )
        var_labels_by_form_lower: dict[str, dict[str, str]] = (
            {
                fk: {vn.lower(): lbl for vn, lbl in fdict.items()}
                for fk, fdict in var_labels_by_form.items()
            }
            if var_labels_by_form
            else {}
        )

        def _lookup_form_var_label(fk_key: str, var_name: str) -> str | None:
            if not var_labels_by_form:
                return None
            fdict = var_labels_by_form.get(fk_key)
            if fdict is None:
                return None
            lbl = fdict.get(var_name)
            if lbl is not None:
                return lbl
            return var_labels_by_form_lower.get(fk_key, {}).get(var_name.lower())

        def _lookup_global_var_label(var_name: str) -> str | None:
            if not global_var_labels:
                return None
            lbl = global_var_labels.get(var_name)
            if lbl is not None:
                return lbl
            return global_var_labels_lower.get(var_name.lower())

        variable_label_index = VariableLabelIndex.from_metadata(
            variables,
            forms,
            variable_labels=global_var_labels,
            variable_labels_by_form=var_labels_by_form,
        )
        ordered_domains = sorted(dict.fromkeys(target_domains))
        multi_ds = len(ordered_domains) > 1
        for dom in ordered_domains:
            dom_recs = records_by_domain.get(dom, [])
            dom_counters = (
                domain_seq_counters.setdefault(dom, {})
                if domain_seq_counters is not None
                else seq_counters
            )
            sdtm_rows = transform_records_to_sdtm_rows(
                dom_recs,
                domain=dom,
                study_key=study_key,
                include_deleted=include_deleted,
                mask_phi=mask_phi,
                seq_counters=dom_counters,
                seq_overrides=seq_overrides,
                lineage_out=lineage_out,
                phi_keys=effective_phi_keys,
                registry=reg,
                enrichment_pipeline=effective_pipeline,
                preserve_record_id=preserve_record_id,
                variable_label_index=variable_label_index,
            )
            std_dom_vars = list(get_sdtm_domain_variables(dom))
            std_upper_set = {v.upper() for v in std_dom_vars} | {
                "STUDYID",
                "DOMAIN",
                "USUBJID",
                f"{dom}SEQ",
                "RECORD_ID",
                "VISITNUM",
                "VISIT",
                "SITEID",
            }
            raw_columns: list[str] = list(std_dom_vars)
            if preserve_record_id and "RECORD_ID" not in raw_columns:
                raw_columns.append("RECORD_ID")
            seen_cols = set(raw_columns)
            for r_dict in sdtm_rows:
                for k in r_dict:
                    if k not in seen_cols and str(k).upper() != "ITEMGROUPDATASEQ":
                        seen_cols.add(k)
                        raw_columns.append(k)
            if allowed_vars is not None:
                allowed_upper = {v.upper() for v in allowed_vars}
                raw_columns = [
                    c for c in raw_columns if c in allowed_vars or c.upper() in allowed_upper
                ]

            columns: list[str] = []
            source_cols_by_out: dict[str, list[str]] = {}
            out_by_upper: dict[str, str] = {}
            for raw_col in raw_columns:
                raw_upper = raw_col.upper()
                if raw_upper == "ITEMGROUPDATASEQ":
                    continue
                if raw_upper in std_upper_set:
                    target_col = raw_upper
                elif canonical_naming_conv is not None:
                    formatted = format_variable_name(
                        raw_col,
                        "sdtm",
                        domain=dom,
                        is_metadata=False,
                    )
                    target_col = formatted.upper() if formatted else raw_upper
                else:
                    target_col = raw_col
                target_upper = target_col.upper()
                existing_out = out_by_upper.get(target_upper)
                if existing_out is None:
                    out_by_upper[target_upper] = target_col
                    columns.append(target_col)
                    source_cols_by_out[target_col] = [raw_col]
                else:
                    if target_col == target_upper and existing_out != target_upper:
                        idx_existing = columns.index(existing_out)
                        columns[idx_existing] = target_upper
                        source_cols_by_out[target_upper] = source_cols_by_out.pop(existing_out)
                        out_by_upper[target_upper] = target_upper
                        existing_out = target_upper
                    source_cols_by_out[existing_out].append(raw_col)

            col_is_birth: dict[str, bool] = {}
            col_is_sensitive: dict[str, bool] = {}
            if mask_phi:
                dom_form_keys_list: list[str] = []
                seen_dom_fks: set[str] = set()
                for rec in dom_recs:
                    rfk_v = _attr_or_key(rec, "form_key", "formKey")
                    rfid_v = _attr_or_key(rec, "form_id", "formId")
                    fk_cand = (
                        str(rfk_v).strip()
                        if rfk_v
                        else (form_key_by_id.get(rfid_v, "") if isinstance(rfid_v, int) else "")
                    )
                    if fk_cand and fk_cand not in seen_dom_fks:
                        seen_dom_fks.add(fk_cand)
                        dom_form_keys_list.append(fk_cand)
                for fk_s, mapped_dom in form_domain_map.items():
                    if (
                        isinstance(fk_s, str)
                        and mapped_dom == dom
                        and (target_form_key is None or fk_s == target_form_key)
                        and fk_s not in seen_dom_fks
                    ):
                        seen_dom_fks.add(fk_s)
                        dom_form_keys_list.append(fk_s)

                inherited_sdtm_sens_targets: set[str] = set()
                fk_iter: list[str | None] = (
                    list(dom_form_keys_list) if dom_form_keys_list else [None]
                )
                for fk_cur in fk_iter:
                    renamed_dom_pairs = _collect_renamed_variable_pairs(
                        effective_pipeline,
                        form_key=fk_cur,
                        domain=dom,
                    )
                    for src_var, tgt_var in renamed_dom_pairs.items():
                        if reg.is_exempt(tgt_var):
                            continue
                        src_lbl = (
                            _lookup_form_var_label(fk_cur, src_var) if fk_cur is not None else None
                        )
                        if src_lbl is None:
                            src_lbl = _lookup_global_var_label(src_var)
                        if reg.is_sensitive(src_var) or (
                            bool(src_lbl)
                            and not reg.is_exempt(src_var)
                            and reg.is_sensitive(src_lbl)
                        ):
                            inherited_sdtm_sens_targets.add(tgt_var)
                            inherited_sdtm_sens_targets.add(tgt_var.upper())

                for col in columns:
                    is_birth = _is_birth_variable(col) and not reg.is_exempt(col)
                    col_is_birth[col] = is_birth
                    if is_birth or reg.is_exempt(col):
                        col_is_sensitive[col] = False
                        continue
                    if (
                        col in inherited_sdtm_sens_targets
                        or col.upper() in inherited_sdtm_sens_targets
                    ):
                        col_is_sensitive[col] = True
                        continue
                    cand_cols: list[str] = [col]
                    for src_c in source_cols_by_out[col]:
                        if src_c not in cand_cols:
                            cand_cols.append(src_c)
                    is_sens = False
                    for cand_col in cand_cols:
                        if not reg.is_exempt(cand_col) and (
                            cand_col in inherited_sdtm_sens_targets
                            or cand_col.upper() in inherited_sdtm_sens_targets
                        ):
                            is_sens = True
                            break
                        cand_labels: list[str] = []
                        for fk_cur in dom_form_keys_list:
                            fk_lbl = _lookup_form_var_label(fk_cur, cand_col)
                            if fk_lbl:
                                cand_labels.append(fk_lbl)
                        if not cand_labels:
                            g_lbl = _lookup_global_var_label(cand_col)
                            if g_lbl:
                                cand_labels.append(g_lbl)
                        if cand_labels:
                            if any(
                                _is_cdisc_identifier_sensitive(
                                    reg,
                                    cand_col,
                                    f"IT.{dom}.{cand_col}",
                                    label=lbl,
                                )
                                for lbl in cand_labels
                            ):
                                is_sens = True
                                break
                        elif _is_cdisc_identifier_sensitive(reg, cand_col, f"IT.{dom}.{cand_col}"):
                            is_sens = True
                            break
                    col_is_sensitive[col] = is_sens

            processed_rows: list[dict[str, Any]] = []
            for r_dict in sdtm_rows:
                clean_row: dict[str, Any] = {}
                for col in columns:
                    val: Any = None
                    for src_c in source_cols_by_out[col]:
                        cand = r_dict.get(src_c)
                        if cand is not None and val != MASKED_SENTINEL:
                            val = cand
                    clean_row[col] = _mask_scalar_if_sensitive(
                        val,
                        var_name=col,
                        mask_phi=mask_phi,
                        registry=reg,
                        as_sdtm=True,
                        is_birth_sdtm=col_is_birth.get(col),
                        is_sensitive=col_is_sensitive.get(col),
                    )
                processed_rows.append(clean_row)
            processed_rows = deduplicate_sdtm_rows(processed_rows, prefer_record_id=True)

            seq_col = f"{dom}SEQ"
            processed_rows.sort(
                key=lambda r: (
                    0 if r.get("USUBJID") else 1,
                    str(r.get("USUBJID") or ""),
                    int(r[seq_col]) if isinstance(r.get(seq_col), int) else 0,
                    str(r.get("RECORD_ID") or ""),
                )
            )

            col_items: list[DatasetJsonColumn] = []
            key_seq = 0
            key_candidates = (
                {"STUDYID", "DOMAIN", "USUBJID"}
                if dom == "DM"
                else {"STUDYID", "USUBJID", seq_col, "RECORD_ID"}
            )
            used_sdtm_oids: set[str] = {"ITEMGROUPDATASEQ"}
            sdtm_col_lookup: list[tuple[str, DatasetJsonColumn]] = []
            for col in columns:
                if col == "ITEMGROUPDATASEQ":
                    continue
                col_vals = [r.get(col) for r in processed_rows]
                col_type: DatasetJsonItemType = (
                    "integer"
                    if col in {seq_col, "AGE"}
                    and all(
                        v is None or (isinstance(v, int) and not isinstance(v, bool))
                        for v in col_vals
                    )
                    else _infer_dataset_json_type_from_values(col_vals)
                )
                if mask_phi and any(v == MASKED_SENTINEL for v in col_vals):
                    col_type = "string"
                k_seq: int | None = None
                if col in key_candidates:
                    key_seq += 1
                    k_seq = key_seq
                out_col_name = col
                base_item_oid = f"IT.{dom}.{make_oid_slug(out_col_name, col)}"
                item_oid = base_item_oid
                oid_idx = 2
                while item_oid in used_sdtm_oids:
                    item_oid = f"{base_item_oid}_{oid_idx}"
                    oid_idx += 1
                used_sdtm_oids.add(item_oid)
                item_obj = DatasetJsonColumn(
                    itemOID=item_oid,
                    name=out_col_name,
                    label=col if use_labels_as_columns else out_col_name,
                    dataType=col_type,
                    keySequence=k_seq,
                )
                col_items.append(item_obj)
                sdtm_col_lookup.append((col, item_obj))

            tuple_rows = tuple(
                tuple(
                    _coerce_dataset_json_cell(r.get(src_col), item_def.data_type)
                    for src_col, item_def in sdtm_col_lookup
                )
                for r in processed_rows
            )
            ig_oid = f"IG.{dom}"
            dom_label = form_name_by_key.get(dom)
            if not dom_label:
                for fk_s, fn_s in form_name_by_key.items():
                    if form_domain_map.get(fk_s) == dom:
                        dom_label = fn_s
                        break
            if not dom_label:
                dom_label = f"{dom} Domain"

            dom_file_oid = (
                (f"{file_oid}.{dom}" if multi_ds else file_oid)
                if file_oid
                else f"DSJ.{make_oid_slug(study_key)}.{dom}"
            )
            datasets[ig_oid] = DatasetJsonEnvelope(
                datasetJSONCreationDateTime=resolved_creation_dt,
                datasetJSONVersion="1.1.0",
                fileOID=dom_file_oid,
                originator="imednet-toolkit",
                sourceSystem=src_system,
                studyOID=study_key,
                metaDataVersionOID=metadata_version_oid,
                itemGroupOID=ig_oid,
                records=len(tuple_rows),
                name=dom,
                label=dom_label,
                columns=tuple(col_items),
                rows=tuple_rows,
            )
    else:
        recs_by_form: dict[str, list[Any]] = {}
        for rec in filtered_records:
            rfk = _attr_or_key(rec, "form_key", "formKey")
            rfid = _attr_or_key(rec, "form_id", "formId")
            fk_s = (
                str(rfk).strip()
                if rfk
                else (
                    form_key_by_id.get(rfid, f"FORM_{rfid}")
                    if isinstance(rfid, int)
                    else "FORM_DEFAULT"
                )
            )
            if target_form_key is not None and fk_s != target_form_key:
                continue
            recs_by_form.setdefault(fk_s, []).append(rec)

        if target_form_key is not None:
            all_form_keys = [target_form_key]
        else:
            all_form_keys = sorted(
                set(recs_by_form.keys())
                | (
                    {
                        fk_s
                        for fid, fk_s in form_key_by_id.items()
                        if allowed_form_ids is None or fid in allowed_form_ids
                    }
                    if form_key_by_id
                    else set(form_name_by_key.keys())
                )
            )
            if not all_form_keys:
                all_form_keys = ["FORM_DEFAULT"]

        def _fmt_meta_col(raw_col: str) -> str:
            if canonical_naming_conv:
                return format_variable_name(raw_col, canonical_naming_conv, is_metadata=True)
            return raw_col

        meta_defs = [
            (_fmt_meta_col("studyKey"), "Study Key", "string", 1),
            (_fmt_meta_col("subjectKey"), "Subject Key", "string", 2),
            (_fmt_meta_col("recordId"), "Record ID", "integer", 3),
            (_fmt_meta_col("visitId"), "Visit ID", "integer", None),
            (_fmt_meta_col("formKey"), "Form Key", "string", None),
        ]

        multi_ds = len(all_form_keys) > 1
        for fk_s in all_form_keys:
            form_recs = sorted(
                recs_by_form.get(fk_s, []),
                key=lambda r: (
                    str(_attr_or_key(r, "subject_key", "subjectKey") or ""),
                    int(_attr_or_key(r, "record_id", "recordId") or 0)
                    if isinstance(_attr_or_key(r, "record_id", "recordId"), int)
                    else 0,
                ),
            )
            form_vmeta = dict(var_meta_by_form.get(fk_s, {}))
            renamed_pairs = _collect_renamed_variable_pairs(effective_pipeline, form_key=fk_s)
            inherited_sens_targets: set[str] = set()
            for src_var, tgt_var in renamed_pairs.items():
                src_info = form_vmeta.get(src_var) or global_var_meta.get(src_var)
                if src_info is not None and tgt_var not in form_vmeta:
                    form_vmeta[tgt_var] = (
                        tgt_var,
                        src_info[1],
                        src_info[2],
                        None,
                        src_info[4],
                        src_info[5],
                    )
                if mask_phi:
                    src_lbl = src_info[0] if src_info is not None else None
                    if reg.is_sensitive(src_var) or (
                        bool(src_lbl) and not reg.is_exempt(src_var) and reg.is_sensitive(src_lbl)
                    ):
                        inherited_sens_targets.add(tgt_var)

            enriched_form_recs: list[tuple[Any, dict[str, Any]]] = []
            present_enriched_keys: set[str] = set()
            mapped_away_sources: set[str] = set()
            for rec in form_recs:
                rdata_raw = _attr_or_key(rec, "record_data", "recordData")
                pre_keys = {str(k) for k in rdata_raw} if isinstance(rdata_raw, Mapping) else set()
                rdata_in = dict(rdata_raw) if isinstance(rdata_raw, Mapping) else {}
                rdata_out = _run_enrichment_record_map(
                    effective_pipeline,
                    rdata_in,
                    mask_phi=mask_phi,
                    form_key=fk_s,
                )
                post_keys = {str(k) for k in rdata_out}
                mapped_away_sources.update(pre_keys - post_keys)
                present_enriched_keys.update(post_keys)
                enriched_form_recs.append((rec, rdata_out))

            replaced_sources = {
                src for src in renamed_pairs if src not in present_enriched_keys
            } | (mapped_away_sources - present_enriched_keys)
            discovered_vars: list[str] = sorted(
                (vn for vn in form_vmeta if vn not in replaced_sources),
                key=lambda vn: (
                    0 if form_vmeta[vn][2] is not None else 1,
                    form_vmeta[vn][2] or 0,
                    vn,
                ),
            )
            seen_vars = set(discovered_vars)
            for _rec, rdata in enriched_form_recs:
                for vk in sorted(rdata.keys(), key=str):
                    vk_s = str(vk)
                    if vk_s and vk_s != "ITEMGROUPDATASEQ" and vk_s not in seen_vars:
                        seen_vars.add(vk_s)
                        discovered_vars.append(vk_s)

            if allowed_vars is not None:
                discovered_vars = [
                    vn
                    for vn in discovered_vars
                    if vn in allowed_vars
                    or (
                        canonical_naming_conv
                        and format_nested_variable_name(
                            vn, canonical_naming_conv, domain=sdtm_domain
                        )
                        in allowed_vars
                    )
                ]

            active_meta_defs: list[tuple[str, str, str, int | None]] = []
            for m_col, m_lbl, m_type, m_kseq in meta_defs:
                if (
                    allowed_vars is not None
                    and m_col not in allowed_vars
                    and m_col
                    not in {
                        meta_defs[0][0],
                        meta_defs[1][0],
                        meta_defs[2][0],
                    }
                ):
                    continue
                active_meta_defs.append((m_col, m_lbl, m_type, m_kseq))

            metadata_lower: set[str] = {"itemgroupdataseq"} | {
                m_col.lower() for m_col, _, _, _ in meta_defs
            }
            used_col_lower: set[str] = {"itemgroupdataseq"} | {
                m_col.lower() for m_col, _, _, _ in active_meta_defs
            }

            # Build normalized row dicts with disambiguated column names
            row_dicts: list[dict[str, Any]] = []
            col_name_for_var: dict[str, str] = {}
            for vn in discovered_vars:
                v_info = form_vmeta.get(vn) or global_var_meta.get(vn)
                lbl = v_info[0] if v_info else vn
                if use_labels_as_columns and lbl:
                    raw_col_cand = lbl
                elif canonical_naming_conv:
                    raw_col_cand = format_nested_variable_name(
                        vn, canonical_naming_conv, domain=sdtm_domain
                    )
                else:
                    raw_col_cand = vn
                col_name_for_var[vn] = prefix_colliding_variable_name(
                    raw_col_cand,
                    metadata_lower=metadata_lower,
                    convention=canonical_naming_conv,
                    used_lower=used_col_lower,
                )

            var_is_sensitive: dict[str, bool] = {}
            if mask_phi:
                for vn in discovered_vars:
                    if vn in inherited_sens_targets:
                        var_is_sensitive[vn] = True
                    else:
                        v_info = form_vmeta.get(vn) or global_var_meta.get(vn)
                        lbl = v_info[0] if v_info else vn
                        pres_oid = v_info[3] if v_info else None
                        cand_item_oid = pres_oid or f"IT.{fk_s}.{make_oid_slug(vn)}"
                        var_is_sensitive[vn] = _is_cdisc_identifier_sensitive(
                            reg, vn, cand_item_oid, label=lbl
                        )

            for rec, rdata in enriched_form_recs:
                row_map: dict[str, Any] = {
                    meta_defs[0][0]: _attr_or_key(rec, "study_key", "studyKey") or study_key,
                    meta_defs[1][0]: _attr_or_key(rec, "subject_key", "subjectKey"),
                    meta_defs[2][0]: _attr_or_key(rec, "record_id", "recordId"),
                    meta_defs[3][0]: _attr_or_key(rec, "visit_id", "visitId"),
                    meta_defs[4][0]: fk_s,
                }
                for vn in discovered_vars:
                    target_col = col_name_for_var[vn]
                    raw_val = rdata.get(vn)
                    row_map[target_col] = _mask_scalar_if_sensitive(
                        raw_val,
                        var_name=vn,
                        mask_phi=mask_phi,
                        registry=reg,
                        is_sensitive=var_is_sensitive.get(vn),
                    )
                row_dicts.append(row_map)

            items_out: list[DatasetJsonColumn] = []
            col_date_order_by_name: dict[str, Literal["MDY", "DMY"]] = {}
            metadata_oids_lower: set[str] = {"itemgroupdataseq"} | {
                f"IT.{fk_s}.{make_oid_slug(m_col)}".lower() for m_col, _, _, _ in meta_defs
            }
            used_oids_lower: set[str] = {"itemgroupdataseq"}
            used_labels_lower: set[str] = set()
            for m_col, m_lbl, m_type, m_kseq in active_meta_defs:
                m_oid = f"IT.{fk_s}.{make_oid_slug(m_col)}"
                used_oids_lower.add(m_oid.lower())
                used_labels_lower.add(m_lbl.lower())
                items_out.append(
                    DatasetJsonColumn(
                        itemOID=m_oid,
                        name=m_col,
                        label=m_lbl,
                        dataType=m_type,  # type: ignore[arg-type]
                        keySequence=m_kseq,
                    )
                )

            for vn in discovered_vars:
                target_col = col_name_for_var[vn]
                v_info = form_vmeta.get(vn) or global_var_meta.get(vn)
                raw_lbl = v_info[0] if v_info else vn
                pres_oid = v_info[3] if v_info else None
                item_lbl = raw_lbl
                if item_lbl.lower() in used_labels_lower:
                    cand_lbl = f"{raw_lbl} ({vn})" if vn and vn != raw_lbl else f"{raw_lbl}_2"
                    lbl_idx = 2
                    while cand_lbl.lower() in used_labels_lower:
                        lbl_idx += 1
                        cand_lbl = f"{raw_lbl}_{lbl_idx}"
                    item_lbl = cand_lbl
                used_labels_lower.add(item_lbl.lower())

                if (
                    pres_oid
                    and pres_oid.lower() not in metadata_oids_lower
                    and pres_oid.lower() not in used_oids_lower
                ):
                    item_oid = pres_oid
                else:
                    slug = make_oid_slug(vn)
                    base_oid = f"IT.{fk_s}.{slug}"
                    if base_oid.lower() in metadata_oids_lower:
                        var_prefix = "VAR_" if canonical_naming_conv == "sdtm" else "var_"
                        base_oid = f"IT.{fk_s}.{var_prefix}{slug}"
                    item_oid = base_oid
                    oid_idx = 2
                    while item_oid.lower() in used_oids_lower:
                        item_oid = f"{base_oid}_{oid_idx}"
                        oid_idx += 1
                used_oids_lower.add(item_oid.lower())

                col_vals = [r.get(target_col) for r in row_dicts]
                declared_type: DatasetJsonItemType = (
                    v_info[1] if v_info else _infer_dataset_json_type_from_values(col_vals)
                )
                target_data_type: DatasetJsonTargetDataType | None = v_info[4] if v_info else None
                col_date_order: Literal["MDY", "DMY"] = v_info[5] if v_info else "MDY"
                col_date_order_by_name[target_col] = col_date_order
                if any(v == MASKED_SENTINEL for v in col_vals) or any(
                    not _try_coerce_dataset_json_cell(v, declared_type, date_order=col_date_order)[
                        1
                    ]
                    for v in col_vals
                ):
                    declared_type = "string"
                    target_data_type = None
                items_out.append(
                    DatasetJsonColumn(
                        itemOID=item_oid,
                        name=target_col,
                        label=item_lbl,
                        dataType=declared_type,
                        targetDataType=target_data_type,
                    )
                )

            tuple_rows = tuple(
                tuple(
                    _coerce_dataset_json_cell(
                        r.get(it.name),
                        it.data_type,
                        date_order=col_date_order_by_name.get(it.name, "MDY"),
                    )
                    for it in items_out
                )
                for r in row_dicts
            )
            ig_oid = form_ig_oid_by_key.get(fk_s, f"IG.{make_oid_slug(fk_s)}")
            form_slug = make_oid_slug(fk_s)
            form_file_oid = (
                (f"{file_oid}.{form_slug}" if multi_ds else file_oid)
                if file_oid
                else f"DSJ.{make_oid_slug(study_key)}.{form_slug}"
            )
            datasets[ig_oid] = DatasetJsonEnvelope(
                datasetJSONCreationDateTime=resolved_creation_dt,
                datasetJSONVersion="1.1.0",
                fileOID=form_file_oid,
                originator="imednet-toolkit",
                sourceSystem=src_system,
                studyOID=study_key,
                metaDataVersionOID=metadata_version_oid,
                itemGroupOID=ig_oid,
                records=len(tuple_rows),
                name=fk_s,
                label=form_name_by_key.get(fk_s, fk_s),
                columns=tuple(items_out),
                rows=tuple_rows,
            )

    return DatasetJsonBundle(
        studyOID=study_key,
        metaDataVersionOID=metadata_version_oid,
        datasetJSONCreationDateTime=resolved_creation_dt,
        datasets=dict(sorted(datasets.items())),
    )


def build_dataset_json_envelope(
    study_key: str,
    *,
    records: Iterable[Any] = (),
    forms: Sequence[Any] = (),
    variables: Sequence[Any] = (),
    visits: Iterable[Any] = (),
    data_dictionary: DataDictionary | None = None,
    as_sdtm: bool | None = None,
    sdtm_domain: str | None = None,
    form_key: str | None = None,
    use_labels_as_columns: bool = False,
    variable_whitelist: Collection[str] | None = None,
    form_whitelist: Collection[int] | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool = False,
    include_deleted: bool = False,
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    enrichment_pipeline: Any = _UNSET_PIPELINE,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    source_system_version: str | None = None,
    seq_counters: dict[str, int] | None = None,
    domain_seq_counters: dict[str, dict[str, int]] | None = None,
    seq_overrides: Mapping[str, int] | None = None,
    lineage_out: dict[str, dict[str, Any]] | None = None,
) -> DatasetJsonEnvelope:
    """Build a flat CDISC Dataset-JSON v1.1 single-dataset envelope."""
    effective_sdtm = bool(sdtm_domain) if as_sdtm is None else bool(as_sdtm)
    bundle = build_dataset_json_bundle(
        study_key,
        records=records,
        forms=forms,
        variables=variables,
        visits=visits,
        data_dictionary=data_dictionary,
        as_sdtm=effective_sdtm,
        sdtm_domain=sdtm_domain,
        form_key=form_key,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        naming_convention=naming_convention,
        preserve_record_id=preserve_record_id,
        include_deleted=include_deleted,
        mask_phi=mask_phi,
        custom_phi_keys=custom_phi_keys,
        enrichment_pipeline=enrichment_pipeline,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        source_system_version=source_system_version,
        seq_counters=seq_counters,
        domain_seq_counters=domain_seq_counters,
        seq_overrides=seq_overrides,
        lineage_out=lineage_out,
    )
    if effective_sdtm and sdtm_domain and sdtm_domain.strip():
        dom_code = resolve_sdtm_domain(sdtm_domain) or sdtm_domain.strip().upper()
        if dom_code in bundle:
            selected = bundle[dom_code]
            if file_oid and selected.file_oid != file_oid:
                return selected.model_copy(update={"file_oid": file_oid})
            return selected
    if form_key and form_key.strip() and form_key.strip() in bundle:
        selected = bundle[form_key.strip()]
        if file_oid and selected.file_oid != file_oid:
            return selected.model_copy(update={"file_oid": file_oid})
        return selected

    if len(bundle.datasets) != 1:
        ds_names = ", ".join(sorted(bundle.datasets.keys()))
        raise ValueError(
            f"Study '{study_key}' resolved {len(bundle.datasets)} datasets ({ds_names}), "
            "which cannot be emitted as a single CDISC Dataset-JSON v1.1 envelope. "
            "Use build_dataset_json_bundle / to_dataset_json_bundle or scope to one dataset "
            "via form_key, a single-item form_whitelist, or sdtm_domain."
        )

    selected = next(iter(bundle.values()))
    if file_oid and selected.file_oid != file_oid:
        return selected.model_copy(update={"file_oid": file_oid})
    return selected


def to_dataset_json(envelope: DatasetJsonEnvelope, *, indent: int = 2) -> str:
    """Serialize a validated :class:`DatasetJsonEnvelope` to deterministic UTF-8 JSON text."""
    payload = envelope.to_json_dict()
    rows_validated = bool(getattr(envelope, "_rows_validated", False))
    metadata_validated = bool(getattr(envelope, "_metadata_validated", False))
    if not rows_validated:
        errors = _validate_dataset_json_mapping(payload)
        if errors:
            raise ValueError(f"Invalid CDISC Dataset-JSON v1.1 envelope: {'; '.join(errors)}")
    elif not metadata_validated:
        errors = _validate_dataset_json_metadata_mapping(payload)
        if errors:
            raise ValueError(f"Invalid CDISC Dataset-JSON v1.1 envelope: {'; '.join(errors)}")
    return json.dumps(payload, indent=indent, ensure_ascii=False) + "\n"


def to_dataset_json_file(
    envelope: DatasetJsonEnvelope,
    file_path: Path | str,
    *,
    indent: int = 2,
) -> None:
    """Write a :class:`DatasetJsonEnvelope` deterministically to *file_path*."""
    rendered = to_dataset_json(envelope, indent=indent)
    dest = Path(file_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(rendered, encoding="utf-8")


def load_dataset_json(source: str | Path | Mapping[str, Any]) -> DatasetJsonEnvelope:
    """Load and validate a CDISC Dataset-JSON v1.1 envelope from JSON text, path, or dict."""
    if isinstance(source, Mapping):
        raw_obj: Any = dict(source)
    else:
        p = Path(source)
        if _is_file_target(source):
            if not _safe_is_file(p):
                raise FileNotFoundError(f"Target file '{source}' does not exist")
            raw_obj = json.loads(p.read_text(encoding="utf-8"))
        elif _safe_is_file(p):
            raw_obj = json.loads(p.read_text(encoding="utf-8"))
        else:
            raw_obj = json.loads(str(source))
    errors = validate_dataset_json(raw_obj if isinstance(raw_obj, Mapping) else {})
    if not isinstance(raw_obj, Mapping):
        raise ValueError("Dataset-JSON root must be a JSON object")
    if errors:
        raise ValueError(f"Invalid CDISC Dataset-JSON v1.1 document: {'; '.join(errors)}")
    return DatasetJsonEnvelope.model_validate(
        raw_obj,
        context={"skip_dataset_json_schema_validation": True},
    )


@lru_cache(maxsize=1)
def _load_dataset_json_schema() -> dict[str, Any]:
    """Read and parse the bundled CDISC Dataset-JSON v1.1 JSON Schema once per process."""
    return dict(json.loads(DATASET_JSON_110_SCHEMA_PATH.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def _get_dataset_json_validator() -> Any:
    """Return a cached Draft202012Validator for the bundled Dataset-JSON v1.1 schema."""
    try:
        import jsonschema
    except ImportError:
        return None
    return jsonschema.Draft202012Validator(_load_dataset_json_schema())


def get_dataset_json_schema() -> dict[str, Any]:
    """Load the bundled official CDISC Dataset-JSON v1.1 JSON Schema."""
    return copy.deepcopy(_load_dataset_json_schema())


def _is_valid_dataset_json_iso_datetime(val: str) -> bool:
    if not _DATASET_JSON_ISO_DATETIME_RE.fullmatch(val):
        return False
    try:
        datetime.fromisoformat(val)
    except ValueError:
        return False
    return True


def _is_valid_dataset_json_iso_date(val: str) -> bool:
    if not _DATASET_JSON_ISO_DATE_RE.fullmatch(val):
        return False
    try:
        date.fromisoformat(val)
    except ValueError:
        return False
    return True


def _is_valid_dataset_json_iso_time(val: str) -> bool:
    if not _DATASET_JSON_ISO_TIME_RE.fullmatch(val):
        return False
    try:
        time.fromisoformat(val)
    except ValueError:
        return False
    return True


def _cell_matches_dataset_json_type(val: Any, item_type: str) -> bool:
    if val is None:
        return True
    if item_type == "string":
        return isinstance(val, str)
    if item_type == "date":
        return isinstance(val, str) and _is_valid_dataset_json_iso_date(val)
    if item_type == "datetime":
        return isinstance(val, str) and _is_valid_dataset_json_iso_datetime(val)
    if item_type == "time":
        return isinstance(val, str) and _is_valid_dataset_json_iso_time(val)
    if item_type == "URI":
        return isinstance(val, str) and bool(val) and not any(ch.isspace() for ch in val)
    if item_type == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if item_type in {"float", "double"}:
        return (
            isinstance(val, (int, float))
            and not isinstance(val, bool)
            and not math.isnan(val)
            and not math.isinf(val)
        )
    if item_type == "decimal":
        if not isinstance(val, str) or not _DATASET_JSON_DECIMAL_RE.fullmatch(val):
            return False
        try:
            return Decimal(val).is_finite()
        except Exception:
            return False
    if item_type == "boolean":
        return isinstance(val, bool)
    return False


def _validate_dataset_json_metadata_mapping(data: Mapping[str, Any]) -> list[str]:
    """Validate Dataset-JSON v1.1 envelope metadata and ``columns`` without scanning ``rows``."""
    errors: list[str] = []

    if "clinicalData" in data or "referenceData" in data:
        errors.append(
            "Legacy Dataset-JSON v1.0 'clinicalData'/'referenceData' nesting is not valid in flat Dataset-JSON v1.1"
        )

    raw_cols = data.get("columns")
    cols_seq: Sequence[Any] | None = (
        raw_cols
        if isinstance(raw_cols, Sequence) and not isinstance(raw_cols, (str, bytes))
        else None
    )
    if cols_seq is not None:
        for c_idx, raw_col in enumerate(cols_seq):
            if isinstance(raw_col, Mapping) and ("OID" in raw_col or "type" in raw_col):
                errors.append(
                    f"[columns.{c_idx}] Legacy v1.0 column keys ('OID'/'type') must use v1.1 'itemOID' and 'dataType'"
                )

    validator = _get_dataset_json_validator()
    if validator is not None:
        schema_data: Mapping[str, Any] = {**data, "rows": []} if "rows" in data else data
        for err in validator.iter_errors(schema_data):
            loc = ".".join(str(part) for part in err.absolute_path)
            errors.append(f"[{loc}] {err.message}" if loc else err.message)

    for dt_key in ("datasetJSONCreationDateTime", "dbLastModifiedDateTime"):
        dt_val = data.get(dt_key)
        if (
            isinstance(dt_val, str)
            and not _is_valid_dataset_json_iso_datetime(dt_val)
            and not any(e.startswith(f"[{dt_key}]") for e in errors)
        ):
            errors.append(
                f"[{dt_key}] Invalid ISO-8601 datetime {dt_val!r}; expected YYYY-MM-DDTHH:MM:SS"
            )

    if cols_seq is not None:
        seen_col_names: set[str] = set()
        seen_item_oids: set[str] = set()
        for c_idx, raw_col in enumerate(cols_seq):
            if not isinstance(raw_col, Mapping):
                continue
            c_name = raw_col.get("name")
            if isinstance(c_name, str) and c_name:
                if c_name in seen_col_names:
                    errors.append(f"[columns.{c_idx}.name] Duplicate column name '{c_name}'")
                seen_col_names.add(c_name)
            c_oid = raw_col.get("itemOID")
            if isinstance(c_oid, str) and c_oid:
                if c_oid in seen_item_oids:
                    errors.append(f"[columns.{c_idx}.itemOID] Duplicate itemOID '{c_oid}'")
                seen_item_oids.add(c_oid)

    return errors


def _validate_dataset_json_mapping(data: Mapping[str, Any]) -> list[str]:
    """Run metadata JSON Schema, timestamp, duplicate column, and fused row/cell checks."""
    errors = _validate_dataset_json_metadata_mapping(data)

    if "rows" not in data:
        return errors

    raw_rows = data["rows"]
    if not isinstance(raw_rows, list):
        errors.append(f"[rows] {raw_rows!r} is not of type 'array'")
        return errors

    raw_records = data.get("records")
    ds_name = str(data.get("name") or "<unnamed>")
    if (
        isinstance(raw_records, int)
        and not isinstance(raw_records, bool)
        and raw_records >= 0
        and raw_records != len(raw_rows)
    ):
        errors.append(
            f"[records] Dataset-JSON dataset '{ds_name}' records ({raw_records}) "
            f"does not match rows length ({len(raw_rows)})"
        )

    raw_cols = data.get("columns")
    cols_seq: Sequence[Any] | None = (
        raw_cols
        if isinstance(raw_cols, Sequence) and not isinstance(raw_cols, (str, bytes))
        else None
    )
    expected_cols = len(cols_seq) if cols_seq is not None else None
    col_types: tuple[str | None, ...] = (
        tuple(
            c_dt
            if (
                isinstance(raw_col, Mapping)
                and isinstance((c_dt := raw_col.get("dataType")), str)
                and c_dt in _VALID_DATASET_JSON_DATA_TYPES
            )
            else None
            for raw_col in cols_seq
        )
        if cols_seq is not None
        else ()
    )
    n_types = len(col_types)

    for r_idx, row in enumerate(raw_rows):
        if not isinstance(row, list):
            errors.append(f"[rows.{r_idx}] {row!r} is not of type 'array'")
            continue
        if expected_cols is not None and len(row) != expected_cols:
            errors.append(
                f"[rows.{r_idx}] Dataset-JSON dataset '{ds_name}' row {r_idx} "
                f"length ({len(row)}) does not match columns count ({expected_cols})"
            )
        for c_idx, cell in enumerate(row):
            if cell is None:
                continue
            if not isinstance(cell, (str, int, float, bool)):
                errors.append(
                    f"[rows.{r_idx}.{c_idx}] {cell!r} is not of type "
                    "'string', 'number', 'integer', 'boolean', 'null'"
                )
                continue
            if c_idx < n_types:
                c_dt = col_types[c_idx]
                if c_dt is not None and not _cell_matches_dataset_json_type(cell, c_dt):
                    errors.append(
                        f"[rows.{r_idx}.{c_idx}] "
                        f"Value {cell!r} does not match declared dataType '{c_dt}'"
                    )

    return errors


def validate_dataset_json(
    target: DatasetJsonEnvelope | Mapping[str, Any] | str | Path,
) -> list[str]:
    """Validate a flat CDISC Dataset-JSON v1.1 document against JSON Schema and tuple invariants."""
    data: Any
    if isinstance(target, DatasetJsonEnvelope):
        data = target.to_json_dict()
    elif isinstance(target, Mapping):
        data = dict(target)
    elif isinstance(target, (str, Path)):
        data, load_err = _parse_json_validation_source(target)
        if load_err is not None:
            return [load_err]
    else:
        return [f"Unsupported target type: {type(target)}"]

    if not isinstance(data, Mapping):
        return ["Dataset-JSON root must be a JSON object"]

    return _validate_dataset_json_mapping(data)


def _get_compiled_odm_xsd_schema(xsd_path: Path, lxml_etree: Any) -> tuple[Any, threading.Lock]:
    """Return a cached compiled ODM ``lxml.etree.XMLSchema`` and its validation lock."""
    cache_key = str(xsd_path)
    with _ODM_XSD_SCHEMA_LOCK:
        cached = _ODM_XSD_SCHEMA_CACHE.get(cache_key)
        if cached is not None:
            return cached
        xsd_parser = lxml_etree.XMLParser(resolve_entities=False, no_network=True)
        xsd_doc = lxml_etree.parse(cache_key, parser=xsd_parser)  # nosemgrep
        compiled = (lxml_etree.XMLSchema(xsd_doc), threading.Lock())
        _ODM_XSD_SCHEMA_CACHE[cache_key] = compiled
        return compiled


def validate_odm_xml(source: str | bytes | Path) -> list[str]:
    """Validate an ODM 1.3.2 XML document safely using ``defusedxml`` and ``cdisc-odm-1.3.2.xsd``."""
    xml_bytes: bytes
    if isinstance(source, Path) or (isinstance(source, str) and _is_file_target(source)):
        p = Path(source)
        if not _safe_is_file(p):
            return [f"FileNotFoundError: Target file '{source}' does not exist"]
        xml_bytes = p.read_bytes()
    elif isinstance(source, bytes):
        xml_bytes = source
    elif isinstance(source, str):
        p = Path(source)
        xml_bytes = p.read_bytes() if _safe_is_file(p) else source.encode("utf-8")
    else:
        return [f"Unsupported XML source type: {type(source)}"]

    # Always parse with defusedxml first to block XXE / entity expansion attacks
    try:
        root = DefusedET.fromstring(xml_bytes)
    except DefusedXmlException as exc:
        return [f"DefusedXmlException ({type(exc).__name__}): {exc}"]
    except DefusedET.ParseError as exc:
        return [f"Invalid XML syntax: {exc}"]

    errors: list[str] = []
    if root.tag not in {f"{{{ODM_NS}}}ODM", "ODM"}:
        errors.append(f"Root element must be ODM, got '{root.tag}'")
        return errors

    odm_file_type = root.attrib.get("FileType", "Snapshot")
    if odm_file_type == "Snapshot":
        for elem in root.iter():
            if elem.attrib.get("TransactionType") == "Remove":
                local_name = elem.tag.rsplit("}", 1)[-1]
                errors.append(
                    f'TransactionType="Remove" on <{local_name}> is not permitted when ODM FileType="Snapshot"'
                )

    try:
        from lxml import etree as lxml_etree  # type: ignore[import-untyped]  # nosemgrep

        parser = lxml_etree.XMLParser(resolve_entities=False, no_network=True)
        doc = lxml_etree.fromstring(xml_bytes, parser=parser)  # nosemgrep
        xml_schema, validate_lock = _get_compiled_odm_xsd_schema(ODM_132_XSD_PATH, lxml_etree)
        with validate_lock:
            if not xml_schema.validate(doc):
                for log_entry in xml_schema.error_log:
                    errors.append(f"[line {log_entry.line}] {log_entry.message}")
    except ImportError:
        pass

    return errors


__all__ = [
    "DATASET_JSON_110_SCHEMA_PATH",
    "DEFAULT_EPOCH_DATETIME",
    "ODM_132_XSD_PATH",
    "UNSCHEDULED_EVENT_OID",
    "build_datadict_from_sdk_metadata",
    "build_dataset_json_bundle",
    "build_dataset_json_envelope",
    "build_odm_archive",
    "get_dataset_json_schema",
    "load_dataset_json",
    "make_location_oid",
    "make_oid_slug",
    "make_study_event_oid",
    "make_user_oid",
    "make_xml_ncname",
    "map_queries_to_annotations",
    "map_revisions_to_audit_records",
    "map_sites_and_users_to_admin_data",
    "merge_odm_archives",
    "normalize_odm_datetime",
    "to_dataset_json",
    "to_dataset_json_file",
    "validate_dataset_json",
    "validate_odm_xml",
]
