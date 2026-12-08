"""Shared CLI helpers for write commands (records create/update/import and subjects register)."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

from imednet.errors import (
    ApiError,
    AuthenticationError,
    AuthorizationError,
    ForbiddenError,
    NotFoundError,
    PathTraversalValidationError,
    RateLimitError,
    UnauthorizedError,
    ValidationError,
)
from imednet.models.jobs import Job, JobStatus
from imednet.utils.batch_coordinator import (
    DEFAULT_BATCH_CHUNK_SIZE,
    BatchSubmissionSummary,
    sanitize_job_diagnostics,
)
from imednet.utils.job_poller import (
    JobFailedError,
    JobPollSummary,
    JobProgressHandler,
    JobTimeoutError,
    format_record_error_line,
)
from imednet.utils.security import (
    SensitivityRegistry,
    build_study_sensitivity_registry,
    sanitize_diagnostic_payload,
    sanitize_diagnostic_text,
)
from imednet.utils.tabular import (
    _INT_LITERAL_RE,
    _SLASH_SPACE_RE,
    _TEXT_LIKE_TYPES,
    MASKED_SENTINEL,
    _coerce_clinical_value,
    _contains_masked_sentinel,
    _resolve_expected_var_type,
    csv_text_to_records,
    csv_to_records,
    ensure_no_masked_sentinel,
)
from imednet.validation.cache import BaseSchemaCache, SchemaCache, ValidationSchemaProtocol

from ..decorators import _redact_secrets
from .args import add_output_format, add_simulation_arg, resolve_output_format
from .context import fetching_status
from .output import display_list, emit_json, format_job_progress, print_error
from .terminal import is_json_output_mode, is_non_interactive, is_tty, supports_live_status

if TYPE_CHECKING:
    from imednet.datadict.models import DataDictionary
    from imednet.sdk import ImednetSDK

_WRITE_RESOURCE_LABELS: dict[str, str] = {
    "records_create": "record submission jobs",
    "records_update": "record update jobs",
    "records_import": "record import jobs",
    "subjects_register": "subject registration jobs",
}

_WRITE_JOB_TABLE_FIELDS: list[str] = [
    "batch_id",
    "job_id",
    "state",
    "progress",
    "total_records",
    "failed_records",
]


def add_write_common_args(
    parser: argparse.ArgumentParser,
    *,
    default_chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
) -> None:
    """Register standard write flags (schema, dry-run, wait, polling, output format)."""
    parser.add_argument(
        "--schema",
        dest="schema_source",
        default=None,
        help=(
            "Validation schema path (.json DataDictionary, .xml ODM, .csv REDCap, .zip CSV archive, "
            "or CSV dir) or 'api' to fetch live study variables."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Validate payload(s) locally without sending HTTP write requests.",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        default=False,
        help="Wait for submitted background job(s) to reach a terminal state.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Maximum seconds to wait when --wait is enabled (default: 300).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="Polling interval in seconds when --wait is enabled (default: 5).",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=default_chunk_size,
        help=f"Maximum records per POST batch chunk (default: {default_chunk_size}).",
    )
    parser.add_argument(
        "--email-notify",
        default=None,
        help="Optional email address or boolean flag for job completion notifications.",
    )
    parser.add_argument(
        "--resolve-results",
        dest="resolve_results",
        action="store_true",
        default=True,
        help="Fetch external resultUrl payloads when --wait is enabled (default).",
    )
    parser.add_argument(
        "--no-resolve-results",
        dest="resolve_results",
        action="store_false",
        help="Skip fetching external resultUrl payloads when --wait is enabled.",
    )
    add_output_format(parser)
    add_simulation_arg(parser)


def validate_write_numeric_flags(
    *,
    chunk_size: int,
    timeout: float,
    interval: float,
) -> None:
    """Validate common numeric write flags before SDK initialization."""
    if chunk_size <= 0:
        print_error("Error: --chunk-size must be a positive integer.")
        sys.exit(1)
    if timeout <= 0:
        print_error("Error: --timeout must be greater than 0.")
        sys.exit(1)
    if interval < 0:
        print_error("Error: --interval cannot be negative.")
        sys.exit(1)


def parse_email_notify(raw_email_notify: str | bool | None) -> bool | str | None:
    """Normalize and validate ``--email-notify`` value into bool or header-safe email string."""
    if raw_email_notify is None:
        return None
    if isinstance(raw_email_notify, bool):
        return raw_email_notify
    if "\r" in raw_email_notify or "\n" in raw_email_notify or "\x00" in raw_email_notify:
        raise ValueError("Invalid --email-notify value: header value must not contain newlines.")
    cleaned = raw_email_notify.strip()
    if not cleaned:
        raise ValueError("Invalid --email-notify value: cannot be empty.")
    low = cleaned.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(
            f"Invalid --email-notify value '{cleaned}': expected 'true', 'false', or a valid email address."
        )
    local, sep, domain = cleaned.partition("@")
    if (
        sep != "@"
        or not local
        or not domain
        or "@" in domain
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
    ):
        raise ValueError(
            f"Invalid --email-notify value '{cleaned}': expected 'true', 'false', or a valid email address."
        )
    return cleaned


def guard_stdin_dash_tty(file_arg: str | None) -> None:
    """Exit 1 before SDK initialization if ``'-'`` is requested on an interactive TTY stdin."""
    if file_arg == "-" and is_tty(sys.stdin):
        print_error(
            "Error: Cannot read '-' from an interactive terminal (TTY) stdin; "
            "pipe JSON or CSV data into stdin or pass a file path."
        )
        sys.exit(1)


def _reject_standalone_imednet_csv(path: Path) -> None:
    """Inspect *path*'s CSV header row and reject standalone iMednet 4-file CSV exports."""
    raw_text = path.read_text(encoding="utf-8-sig")
    if not raw_text.strip():
        return
    reader = csv.reader(io.StringIO(raw_text))
    headers = next(reader, None)
    if headers is None:
        return
    from imednet.datadict.loaders.redcap import detect_imednet_standalone_csv_kind

    standalone_kind = detect_imednet_standalone_csv_kind(headers)
    if standalone_kind is not None:
        raise ValueError(
            f"Standalone iMednet CSV file '{standalone_kind}' detected at '{path}'; "
            "provide a 4-file CSV directory or .zip archive instead."
        )


def load_offline_schema(
    schema_source: str | Path,
    *,
    study_key: str | None = None,
    strict: bool = False,
) -> DataDictionary:
    """Load an offline :class:`DataDictionary` from JSON, ODM XML, REDCap CSV, ZIP, or CSV dir."""
    eff_study_key = study_key if study_key else None
    path = Path(schema_source)
    if not path.exists():
        raise ValueError(f"Schema path not found: '{schema_source}'")
    if path.is_dir():
        from imednet.datadict import load_from_csv

        return load_from_csv(path, study_key=eff_study_key, strict=strict)
    suffix = path.suffix.lower()
    if suffix == ".zip":
        from imednet.datadict import load_from_csv

        return load_from_csv(path, study_key=eff_study_key, strict=strict)
    if suffix == ".json":
        from imednet.datadict.models import DataDictionary

        dd = DataDictionary.model_validate_json(path.read_text(encoding="utf-8"))
        if eff_study_key:
            dd.metadata.studyKey = eff_study_key
        return dd
    if suffix == ".xml":
        from imednet.datadict import load_from_cdisc_odm

        return load_from_cdisc_odm(path, study_key=eff_study_key, strict=strict)
    if suffix == ".csv":
        _reject_standalone_imednet_csv(path)
        from imednet.datadict import load_from_redcap

        return load_from_redcap(path, study_key=eff_study_key, strict=strict)
    raise ValueError(
        f"Unsupported schema file format '{path.suffix}'. "
        "Expected .json, .xml, .csv, .zip, or directory."
    )


def resolve_cli_schema(
    sdk: ImednetSDK,
    study_key: str,
    schema_source: str | None,
    *,
    dry_run: bool = False,
) -> ValidationSchemaProtocol | None:
    """Resolve ``--schema`` from disk or live study API variables."""
    if not schema_source:
        if dry_run:
            from imednet.datadict import load_from_api
            from imednet.datadict.loaders.api import can_load_from_api

            if can_load_from_api(sdk):
                return load_from_api(sdk, study_key)
        return None
    if schema_source.strip().lower() == "api":
        cache = SchemaCache()
        cache.refresh(sdk.forms, sdk.variables, study_key=study_key)
        return cache
    return load_offline_schema(schema_source, study_key=study_key)


def _unquote_double_quoted_literal(raw_val: str) -> str | None:
    """Return unescaped string if ``raw_val`` is wrapped in double quotes, else ``None``."""
    stripped = raw_val.strip()
    if len(stripped) < 2 or stripped[0] != '"' or stripped[-1] != '"':
        return None
    try:
        loaded = json.loads(stripped)
        if isinstance(loaded, str):
            return loaded
    except ValueError:
        pass
    return stripped[1:-1].replace('\\"', '"').replace("\\\\", "\\")


def _resolve_cli_var_type(
    schema: ValidationSchemaProtocol | None,
    *,
    form_key: str | None,
    form_id: int | None,
    var_name: str,
    study_key: str | None = None,
) -> str | None:
    """Resolve normalized variable type from *schema* and optional form context."""
    if schema is None:
        return None
    direct = _resolve_expected_var_type(
        schema,
        form_key,
        form_id,
        var_name,
        study_key=study_key,
    )
    if direct is not None:
        return direct
    if form_key or form_id is not None:
        return None

    # Form-less update fallback: check if variable has a single unambiguous type across forms
    candidate_fks: Sequence[str]
    if isinstance(schema, BaseSchemaCache):
        candidate_fks = list(schema.forms_for_study(study_key) if study_key else schema.forms)
    else:
        forms_attr = getattr(schema, "forms", None)
        if isinstance(forms_attr, Sequence):
            candidate_fks = [
                str(getattr(f, "form_key", None) or getattr(f, "formKey", ""))
                for f in forms_attr
                if getattr(f, "form_key", None) or getattr(f, "formKey", None)
            ]
        else:
            candidate_fks = []

    matched_types: set[str] = set()
    for fk in candidate_fks:
        form_vars: Mapping[str, Any] = (
            schema.variables_for_form(fk, study_key=study_key)
            if isinstance(schema, BaseSchemaCache)
            else schema.variables_for_form(fk)
        )
        if form_vars and var_name in form_vars:
            raw = getattr(form_vars[var_name], "variable_type", None) or getattr(
                form_vars[var_name], "variableType", None
            )
            if isinstance(raw, str) and raw.strip():
                normalized = re.sub(r"[\s_-]+", " ", raw.strip().lower())
                matched_types.add(_SLASH_SPACE_RE.sub("/", normalized))
    if len(matched_types) == 1:
        return next(iter(matched_types))
    return None


def parse_key_value_pairs(
    pairs: Sequence[str] | None,
    *,
    schema: ValidationSchemaProtocol | None = None,
    form_key: str | None = None,
    form_id: int | None = None,
    study_key: str | None = None,
) -> dict[str, Any]:
    """Parse repeatable ``KEY=VALUE`` pairs from ``-d/--data`` flags with optional schema types."""
    if not pairs:
        return {}
    parsed: dict[str, Any] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --data entry '{item}': expected KEY=VALUE format.")
        raw_key, _, raw_val = item.partition("=")
        key = raw_key.strip()
        if not key:
            raise ValueError(f"Invalid --data entry '{item}': variable name cannot be empty.")
        if _contains_masked_sentinel(raw_val):
            raise ValueError(
                f"Variable '{key}' contains masked PHI sentinel '{MASKED_SENTINEL}' and cannot be submitted."
            )
        unquoted = _unquote_double_quoted_literal(raw_val)
        if unquoted is not None:
            if _contains_masked_sentinel(unquoted):
                raise ValueError(
                    f"Variable '{key}' contains masked PHI sentinel '{MASKED_SENTINEL}' and cannot be submitted."
                )
            parsed[key] = unquoted
            continue

        expected_var_type = _resolve_cli_var_type(
            schema,
            form_key=form_key,
            form_id=form_id,
            var_name=key,
            study_key=study_key,
        )
        if expected_var_type in _TEXT_LIKE_TYPES:
            parsed[key] = raw_val
            continue
        val_stripped = raw_val.strip()
        if expected_var_type is None:
            if _INT_LITERAL_RE.match(val_stripped):
                parsed[key] = int(val_stripped)
            else:
                parsed[key] = _coerce_clinical_value(
                    raw_val,
                    from_csv_str=True,
                    expected_var_type=None,
                )
        elif expected_var_type in {"checkbox", "check box"} and val_stripped.lower() in {
            "true",
            "false",
        }:
            parsed[key] = val_stripped.lower() == "true"
        else:
            parsed[key] = _coerce_clinical_value(
                raw_val,
                from_csv_str=True,
                expected_var_type=expected_var_type,
            )
    return parsed


def parse_json_records_text(raw_text: str, *, source_label: str) -> list[dict[str, Any]]:
    """Parse a JSON object or JSON array of record payload dicts."""
    try:
        loaded = json.loads(raw_text)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {source_label}: {exc}") from exc

    if isinstance(loaded, dict):
        if ("items" in loaded and ("schemaVersion" in loaded or "resource" in loaded)) or (
            isinstance(loaded.get("data"), list)
            and not any(k in loaded for k in ("formKey", "form_key", "formId", "form_id"))
        ):
            raise ValueError(
                f"JSON payload in {source_label} is a list response envelope, "
                "not a Record write payload or array of Record payloads."
            )
        items = [loaded]
    elif isinstance(loaded, list) and all(isinstance(x, dict) for x in loaded):
        items = list(loaded)
    else:
        raise ValueError(
            f"JSON payload in {source_label} must be a JSON object or array of objects."
        )
    ensure_no_masked_sentinel(items)
    return items


def parse_stdin_records_text(
    raw_text: str,
    *,
    schema: ValidationSchemaProtocol | None = None,
    study_key: str | None = None,
    default_form_key: str | None = None,
    default_form_id: int | None = None,
) -> list[dict[str, Any]]:
    """Auto-detect and parse piped JSON or CSV record payloads from stdin text."""
    cleaned = raw_text.lstrip("\ufeff")
    stripped = cleaned.lstrip()
    if not stripped:
        raise ValueError("Empty input received from stdin ('-').")
    if stripped[0] in {"{", "["}:
        return parse_json_records_text(cleaned, source_label="stdin")
    if "\n" not in stripped.rstrip():
        try:
            json.loads(stripped)
        except ValueError:
            pass
        else:
            raise ValueError("JSON payload in stdin must be a JSON object or array of objects.")
    return csv_text_to_records(
        cleaned,
        schema=schema,
        study_key=study_key,
        default_form_key=default_form_key,
        default_form_id=default_form_id,
    )


def load_records_from_path_or_stdin(
    file_arg: str,
    *,
    schema: ValidationSchemaProtocol | None = None,
    study_key: str | None = None,
    default_form_key: str | None = None,
    default_form_id: int | None = None,
) -> list[dict[str, Any]]:
    """Load record payloads from ``'-'`` (piped stdin JSON or CSV), ``.json``, or ``.csv``."""
    if file_arg == "-":
        if is_tty(sys.stdin):
            raise ValueError(
                "Cannot read '-' from an interactive terminal (TTY) stdin; "
                "pipe JSON or CSV data into stdin or pass a file path."
            )
        return parse_stdin_records_text(
            sys.stdin.read(),
            schema=schema,
            study_key=study_key,
            default_form_key=default_form_key,
            default_form_id=default_form_id,
        )
    file_path = Path(file_arg)
    if not file_path.exists():
        raise ValueError(f"Input file not found: '{file_arg}'")
    if file_path.suffix.lower() == ".json":
        return parse_json_records_text(
            file_path.read_text(encoding="utf-8"), source_label=str(file_path)
        )
    return csv_to_records(
        file_path,
        schema=schema,
        study_key=study_key,
        default_form_key=default_form_key,
        default_form_id=default_form_id,
    )


def _extract_subject_identifier(rec: Mapping[str, Any]) -> str | None:
    for key in (
        "subjectKey",
        "subject_key",
        "subjectOid",
        "subject_oid",
        "subjectId",
        "subject_id",
    ):
        val = rec.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            if val.strip():
                return val.strip()
        else:
            return str(val)
    return None


def _coerce_optional_form_id(rec: Mapping[str, Any]) -> int | None:
    raw_fid = rec.get("formId")
    if raw_fid is None:
        raw_fid = rec.get("form_id")
    if raw_fid is None or isinstance(raw_fid, bool):
        return None
    if isinstance(raw_fid, int):
        return raw_fid
    if isinstance(raw_fid, str) and raw_fid.strip().lstrip("-").isdigit():
        return int(raw_fid.strip())
    return None


def merge_inline_data_overrides(
    rec: Mapping[str, Any],
    data_pairs: Sequence[str] | None,
    *,
    schema: ValidationSchemaProtocol | None = None,
    study_key: str | None = None,
    default_form_key: str | None = None,
    default_form_id: int | None = None,
) -> dict[str, Any]:
    """Merge repeatable ``-d/--data`` key-value overrides into a copied record payload dict."""
    merged = dict(rec)
    if not data_pairs:
        return merged
    raw_fk = merged.get("formKey") or merged.get("form_key")
    rec_form_key = str(raw_fk).strip() if isinstance(raw_fk, str) and raw_fk.strip() else None
    rec_form_id = _coerce_optional_form_id(merged)
    if rec_form_key is None and rec_form_id is None:
        if default_form_key and default_form_key.strip():
            rec_form_key = default_form_key.strip()
        else:
            rec_form_id = default_form_id
    coerced_inline = parse_key_value_pairs(
        data_pairs,
        schema=schema,
        form_key=rec_form_key,
        form_id=rec_form_id,
        study_key=study_key,
    )
    existing_data = dict(merged.get("data") or merged.get("recordData") or {})
    existing_data.update(coerced_inline)
    merged["data"] = existing_data
    return merged


def assemble_cli_write_records(
    args: argparse.Namespace,
    *,
    schema: ValidationSchemaProtocol | None = None,
    study_key: str | None = None,
    is_subject_registration: bool = False,
    is_update: bool = False,
) -> list[dict[str, Any]]:
    """Unify CLI payload assembly for ``records create/update`` and ``subjects register``."""
    if args.input_file and args.json_payload:
        raise ValueError("Cannot combine --file and --json.")

    data_pairs: Sequence[str] | None = getattr(args, "data_pairs", None)
    # Validate syntax and masked sentinels in -d flags up front even if input file is empty.
    if data_pairs:
        parse_key_value_pairs(data_pairs)

    form_id_arg: int | None = getattr(args, "form_id", None)
    record_id_arg: int | None = getattr(args, "record_id", None)
    record_oid_arg: str | None = getattr(args, "record_oid", None)
    visit_id_arg: int | None = getattr(args, "visit_id", None)
    record_status_arg: str | None = getattr(args, "record_status", None)
    reason_for_change_arg: str | None = getattr(args, "reason_for_change", None)
    subject_key_arg: str | None = getattr(args, "subject_key", None)
    subject_oid_arg: str | None = getattr(args, "subject_oid", None)
    subject_id_arg: int | None = getattr(args, "subject_id", None)
    site_name_arg: str | None = getattr(args, "site_name", None)
    site_id_arg: int | None = getattr(args, "site_id", None)
    interval_name_arg: str | None = getattr(args, "interval_name", None)
    interval_id_arg: int | None = getattr(args, "interval_id", None)

    resolved_study_key = study_key or getattr(args, "study_key", None)
    records: list[dict[str, Any]]
    if args.input_file:
        records = load_records_from_path_or_stdin(
            args.input_file,
            schema=schema,
            study_key=resolved_study_key,
            default_form_key=args.form_key,
            default_form_id=form_id_arg,
        )
    elif args.json_payload:
        records = parse_json_records_text(args.json_payload, source_label="--json")
    elif is_subject_registration:
        if (not args.form_key and form_id_arg is None) or (
            not site_name_arg and site_id_arg is None
        ):
            raise ValueError(
                "Provide --file, --json, or both --form-key and --site-name to register a subject."
            )
        records = [{"data": {}}]
    elif is_update:
        has_target = bool(
            record_id_arg is not None
            or record_oid_arg
            or visit_id_arg is not None
            or interval_name_arg
            or interval_id_arg is not None
        )
        if not has_target:
            raise ValueError(
                "Provide --file, --json, or a target selector (--record-id, --record-oid, "
                "--visit-id, --interval-name, or --interval-id) to update a record."
            )
        if not (data_pairs or record_status_arg or reason_for_change_arg):
            raise ValueError(
                "Provide -d/--data, --record-status, or --reason-for-change to update a record."
            )
        records = [{}]
    else:
        if not args.form_key and form_id_arg is None:
            raise ValueError(
                "Provide --file, --json, or at least --form-key / --form-id to create a record."
            )
        records = [{"data": {}}]

    if subject_key_arg and len(records) > 1:
        existing_subjects = {
            sid for r in records if (sid := _extract_subject_identifier(r)) is not None
        }
        missing_count = sum(1 for r in records if _extract_subject_identifier(r) is None)
        if missing_count > 0 and (is_subject_registration or len(existing_subjects) > 1):
            raise ValueError(
                "Cannot apply --subject-key across multi-Subject inputs lacking subject keys."
            )

    resolved: list[dict[str, Any]] = []
    for item in records:
        rec = dict(item)
        if args.form_key and not (rec.get("formKey") or rec.get("form_key")):
            rec["formKey"] = args.form_key
        elif form_id_arg is not None and rec.get("formId") is None and rec.get("form_id") is None:
            rec["formId"] = form_id_arg

        if (
            record_id_arg is not None
            and rec.get("recordId") is None
            and rec.get("record_id") is None
        ):
            rec["recordId"] = record_id_arg
        elif record_oid_arg and not (rec.get("recordOid") or rec.get("record_oid")):
            rec["recordOid"] = record_oid_arg

        if visit_id_arg is not None and rec.get("visitId") is None and rec.get("visit_id") is None:
            rec["visitId"] = visit_id_arg

        if _extract_subject_identifier(rec) is None:
            if subject_key_arg:
                rec["subjectKey"] = subject_key_arg
            elif subject_oid_arg:
                rec["subjectOid"] = subject_oid_arg
            elif subject_id_arg is not None:
                rec["subjectId"] = subject_id_arg

        if site_name_arg and not (rec.get("siteName") or rec.get("site_name")):
            rec["siteName"] = site_name_arg
        elif site_id_arg is not None and rec.get("siteId") is None and rec.get("site_id") is None:
            rec["siteId"] = site_id_arg

        if interval_name_arg and not (rec.get("intervalName") or rec.get("interval_name")):
            rec["intervalName"] = interval_name_arg
        elif (
            interval_id_arg is not None
            and rec.get("intervalId") is None
            and rec.get("interval_id") is None
        ):
            rec["intervalId"] = interval_id_arg

        if record_status_arg:
            rec["recordStatus"] = record_status_arg
        if reason_for_change_arg:
            rec["reasonForChange"] = reason_for_change_arg

        if data_pairs:
            rec = merge_inline_data_overrides(
                rec,
                data_pairs,
                schema=schema,
                study_key=resolved_study_key,
                default_form_key=args.form_key,
                default_form_id=form_id_arg,
            )

        resolved.append(rec)

    ensure_no_masked_sentinel(resolved)
    return resolved


def make_job_progress_callback(status_ctrl: Any = None) -> JobProgressHandler:
    """Create a job polling progress callback that updates ``status_ctrl`` or live stderr."""

    def _on_progress(event: Any) -> None:
        msg = format_job_progress(event)
        if status_ctrl is not None and hasattr(status_ctrl, "update"):
            status_ctrl.update(msg)
        elif supports_live_status(sys.stderr):
            try:
                sys.stderr.write(f"\r\033[K{msg}")
                sys.stderr.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass

    return _on_progress


@contextmanager
def write_progress_context(
    action_label: str,
    study_key: str,
    *,
    no_interactive: bool = False,
    output_format: str | None = None,
    dry_run: bool = False,
) -> Iterator[JobProgressHandler | None]:
    """Manage spinner and polling progress callbacks while honoring dry-run/non-interactive/JSON modes."""
    if dry_run:
        yield None
        return
    resolved_format = resolve_output_format(output_format)
    quiet = (
        no_interactive or resolved_format == "json" or is_non_interactive() or is_json_output_mode()
    )
    if quiet:
        yield None
        return

    with fetching_status(action_label, study_key) as status_ctrl:
        yield make_job_progress_callback(status_ctrl)


def coerce_batch_summary(
    raw_result: Any,
    *,
    study_key: str,
    total_records: int,
    dry_run: bool = False,
    skipped_count: int = 0,
    wait_for_completion: bool = False,
) -> BatchSubmissionSummary:
    """Coerce an SDK batch response (or mocked Job) into a :class:`BatchSubmissionSummary`."""
    if isinstance(raw_result, BatchSubmissionSummary):
        if skipped_count:
            raw_result.skipped_count = skipped_count
        return raw_result
    if isinstance(raw_result, Job):
        return BatchSubmissionSummary(
            study_key=study_key,
            jobs=[raw_result],
            chunk_sizes=[total_records] if total_records else [],
            total_records=total_records,
            skipped_count=skipped_count,
            dry_run=dry_run,
            wait_for_completion=wait_for_completion,
        )
    return BatchSubmissionSummary(
        study_key=study_key,
        jobs=[],
        chunk_sizes=[],
        total_records=total_records,
        skipped_count=skipped_count,
        dry_run=dry_run,
        wait_for_completion=wait_for_completion,
    )


def _sanitize_job_for_cli(
    job: Job,
    *,
    study_key: str | None = None,
    registry: SensitivityRegistry | None = None,
) -> Job:
    """Return a copy of ``job`` sanitized for secrets and study-scoped PHI."""
    reg = registry if registry is not None else _resolve_cli_study_registry(study_key)
    sanitized = sanitize_job_diagnostics(job, study_key=study_key, registry=reg)
    if isinstance(sanitized, JobStatus) and reg is not None:
        updates: dict[str, Any] = {}
        if sanitized.results is not None:
            updates["results"] = sanitize_diagnostic_payload(sanitized.results, registry=reg)
        if isinstance(sanitized.result_error, str) and sanitized.result_error:
            updates["result_error"] = _redact_secrets(
                sanitize_diagnostic_text(sanitized.result_error, registry=reg)
            )
        if updates:
            return sanitized.model_copy(update=updates)
    return sanitized


def summary_from_job_failure(
    exc: JobFailedError,
    *,
    study_key: str,
    total_records: int,
    skipped_count: int = 0,
) -> BatchSubmissionSummary:
    """Construct a :class:`BatchSubmissionSummary` from a raised :class:`JobFailedError`."""
    for attr in ("partial_summary", "batch_summary"):
        partial = getattr(exc, attr, None)
        if isinstance(partial, BatchSubmissionSummary):
            if skipped_count and not partial.skipped_count:
                partial.skipped_count = skipped_count
            return partial
    committed_jobs = getattr(exc, "jobs", None)
    if isinstance(committed_jobs, list) and committed_jobs:
        jobs: list[Job] = [_sanitize_job_for_cli(j, study_key=study_key) for j in committed_jobs]
    elif exc.status is not None:
        jobs = [_sanitize_job_for_cli(exc.status, study_key=study_key)]
    else:
        jobs = []

    raw_chunk_sizes = getattr(exc, "chunk_sizes", None)
    if isinstance(raw_chunk_sizes, list) and raw_chunk_sizes:
        chunk_sizes = list(raw_chunk_sizes)
    elif jobs and total_records:
        chunk_sizes = [total_records]
    else:
        chunk_sizes = []

    fail_key = getattr(exc.status, "batch_id", None) or getattr(exc, "batch_id", None) or "failed"
    results_map = {j.batch_id: j for j in jobs if isinstance(j, JobStatus) and j.batch_id}
    poll_summary = JobPollSummary(
        study_key=study_key,
        results=results_map,
        failures={str(fail_key): exc},
        elapsed_total=0.0,
    )
    return BatchSubmissionSummary(
        study_key=study_key,
        jobs=jobs,
        chunk_sizes=chunk_sizes,
        total_records=total_records,
        skipped_count=skipped_count,
        poll_summary=poll_summary,
        wait_for_completion=True,
        has_error=True,
    )


def _serialize_job_for_json(
    job: Job,
    *,
    study_key: str | None = None,
    registry: SensitivityRegistry | None = None,
) -> dict[str, Any]:
    """Serialize a sanitized :class:`Job` or :class:`JobStatus` including computed record counts."""
    reg = registry if registry is not None else _resolve_cli_study_registry(study_key)
    sanitized = _sanitize_job_for_cli(job, study_key=study_key, registry=reg)
    dumped = cast(
        dict[str, Any],
        sanitize_diagnostic_payload(
            sanitized.model_dump(mode="json", by_alias=True),
            registry=reg,
        ),
    )
    if isinstance(sanitized, JobStatus):
        dumped["totalRecords"] = sanitized.total_records
        dumped["successfulRecords"] = sanitized.successful_records
        dumped["failedRecords"] = sanitized.failed_records
        if sanitized.result_error is not None:
            dumped["resultError"] = sanitized.result_error
    return dumped


def _summary_to_json_item(summary: BatchSubmissionSummary) -> dict[str, Any]:
    reg = _resolve_cli_study_registry(summary.study_key)
    sanitized_jobs = [
        _serialize_job_for_json(j, study_key=summary.study_key, registry=reg) for j in summary.jobs
    ]
    sanitized_report = (
        cast(
            dict[str, Any],
            sanitize_diagnostic_payload(summary.validation_report.to_dict(), registry=reg),
        )
        if summary.validation_report is not None
        else None
    )
    sanitized_record_errors = cast(
        list[dict[str, Any]],
        sanitize_diagnostic_payload(summary.record_errors, registry=reg),
    )
    item: dict[str, Any] = {
        "studyKey": summary.study_key,
        "dryRun": summary.dry_run,
        "totalRecords": summary.total_records,
        "skippedCount": summary.skipped_count,
        "chunkCount": summary.chunk_count,
        "batchIds": summary.batch_ids,
        "createdRecordIds": summary.created_record_ids,
        "enrolledSubjectKeys": summary.enrolled_subject_keys,
        "recordErrors": sanitized_record_errors,
        "allSuccessful": summary.all_successful,
        "jobs": sanitized_jobs,
        "validationReport": sanitized_report,
    }
    if summary.unsubmitted_chunks:
        item["unsubmittedChunks"] = sanitize_diagnostic_payload(
            summary.unsubmitted_chunks,
            registry=reg,
        )
    return item


def _plain_job_state(state: Any) -> str | None:
    """Return a plain string job state name without Enum ``<JobState.*>`` repr formatting."""
    if state is None:
        return None
    raw_val = getattr(state, "value", state)
    return str(raw_val)


MAX_DISPLAYED_RECORD_ERRORS = 10


def _resolve_cli_study_registry(study_key: str | None) -> SensitivityRegistry | None:
    """Build a study-scoped SensitivityRegistry including configured custom PHI fields."""
    if not study_key or not str(study_key).strip():
        return None
    try:
        from .export import resolve_cli_phi_fields

        phi_fields = resolve_cli_phi_fields(str(study_key).strip())
        return build_study_sensitivity_registry(phi_fields)
    except Exception:
        return None


def format_bounded_record_error_lines(
    record_errors: Sequence[Any],
    *,
    study_key: str | None = None,
    max_lines: int = MAX_DISPLAYED_RECORD_ERRORS,
    registry: SensitivityRegistry | None = None,
) -> list[str]:
    """Format PHI-sanitized per-record error items bounded to ``max_lines`` plus overflow count."""
    if not record_errors:
        return []
    reg = registry if registry is not None else _resolve_cli_study_registry(study_key)
    formatted: list[str] = []
    for idx, raw_item in enumerate(record_errors, start=1):
        if raw_item is None:
            continue
        formatted.append(
            _redact_secrets(f"  - {format_record_error_line(raw_item, index=idx, registry=reg)}")
        )

    bounded = formatted[:max_lines]
    remaining = len(formatted) - len(bounded)
    if remaining > 0:
        bounded.append(f"  ... and {remaining} more record error(s) omitted.")
    return bounded


def _format_summary_failure_message(summary: BatchSubmissionSummary) -> str:
    reg = _resolve_cli_study_registry(summary.study_key)
    details: list[str] = []
    for job in summary.jobs:
        sanitized = _sanitize_job_for_cli(job, study_key=summary.study_key, registry=reg)
        bid = sanitized.batch_id or sanitized.job_id or "unknown"
        failed_count = getattr(sanitized, "failed_records", 0)
        res_err = getattr(sanitized, "result_error", None)
        if (
            getattr(sanitized, "is_failed", False)
            or (isinstance(failed_count, int) and failed_count > 0)
            or bool(res_err)
            or (summary.wait_for_completion and not getattr(sanitized, "is_successful", False))
        ):
            part = f"{bid} (state={_plain_job_state(sanitized.state)})"
            if isinstance(failed_count, int) and failed_count > 0:
                part += f", failed_records={failed_count}"
            if res_err:
                part += f", result_error={res_err}"
            details.append(part)
    if summary.poll_summary is not None and summary.poll_summary.failures:
        for bid, err in summary.poll_summary.failures.items():
            err_msg = _redact_secrets(sanitize_diagnostic_text(str(err), registry=reg))
            if not any(bid in existing for existing in details):
                details.append(f"{bid}: {err_msg}")
    if summary.unsubmitted_records:
        details.append(f"unsubmitted_records={len(summary.unsubmitted_records)}")
    suffix = f": {'; '.join(details)}" if details else "."
    return _redact_secrets(
        sanitize_diagnostic_text(
            f"Batch write failed for study '{summary.study_key}'{suffix}",
            registry=reg,
        )
    )


def _render_committed_jobs_table(summary: BatchSubmissionSummary, *, resource: str) -> None:
    reg = _resolve_cli_study_registry(summary.study_key)
    sanitized_jobs = [
        _sanitize_job_for_cli(j, study_key=summary.study_key, registry=reg) for j in summary.jobs
    ]
    rows = [
        {
            "batch_id": j.batch_id,
            "job_id": j.job_id,
            "state": _plain_job_state(j.state),
            "progress": getattr(j, "progress", None),
            "total_records": getattr(j, "total_records", None),
            "failed_records": getattr(j, "failed_records", None),
        }
        for j in sanitized_jobs
    ]
    human_label = _WRITE_RESOURCE_LABELS.get(resource, resource.replace("_", " "))
    display_list(
        rows,
        human_label,
        fields=_WRITE_JOB_TABLE_FIELDS,
        output_format="table",
        details=sanitized_jobs,
        interactive=False,
    )


def _format_exception_batch_context(partial: BatchSubmissionSummary | None) -> str:
    if partial is None:
        return ""
    context_parts: list[str] = []
    if partial.batch_ids:
        context_parts.append(f"accepted_batches={partial.batch_ids}")
    if partial.poll_summary is not None and partial.poll_summary.terminal_statuses:
        states = {
            bid: _plain_job_state(st.state)
            for bid, st in partial.poll_summary.terminal_statuses.items()
        }
        context_parts.append(f"settled_states={states}")
    if partial.unsubmitted_records:
        context_parts.append(f"unsubmitted_records={len(partial.unsubmitted_records)}")
    return f" ({'; '.join(context_parts)})" if context_parts else ""


def _format_cli_write_exception(
    exc: Exception,
    *,
    partial: BatchSubmissionSummary | None = None,
) -> tuple[str, str]:
    resolved_partial = partial
    if resolved_partial is None:
        for attr in ("partial_summary", "batch_summary"):
            cand = getattr(exc, attr, None)
            if isinstance(cand, BatchSubmissionSummary):
                resolved_partial = cand
                break
    reg = _resolve_cli_study_registry(
        resolved_partial.study_key if resolved_partial is not None else None
    )
    scrubbed_exc = sanitize_diagnostic_text(str(exc), registry=reg) if reg is not None else str(exc)
    formatted_body = _redact_secrets(
        _redact_secrets(scrubbed_exc) + _format_exception_batch_context(resolved_partial)
    )
    if isinstance(exc, (ValidationError, ValueError, TypeError)):
        prefix = "Validation Error"
    elif isinstance(exc, (AuthenticationError, UnauthorizedError)):
        prefix = "Authentication Failed"
    elif isinstance(exc, (AuthorizationError, ForbiddenError)):
        prefix = "Permission Denied"
    elif isinstance(exc, RateLimitError):
        prefix = "Rate Limit Exceeded"
    elif isinstance(exc, NotFoundError):
        prefix = "Not Found"
    elif isinstance(exc, (JobFailedError, JobTimeoutError)):
        prefix = "Job Error"
    elif isinstance(exc, ApiError):
        prefix = "API Error"
    else:
        prefix = "Error"
    return f"{prefix}: {formatted_body}", formatted_body


def _render_validation_warnings(summary: BatchSubmissionSummary) -> None:
    """Print deduplicated, PHI-sanitized validation warnings in text output mode."""
    report = summary.validation_report
    if report is None or not report.warnings:
        return
    reg = _resolve_cli_study_registry(summary.study_key)
    seen: set[tuple[str | None, str]] = set()
    for warn in report.warnings:
        safe_msg = _redact_secrets(sanitize_diagnostic_text(warn.message, registry=reg))
        key = (warn.rule_id, safe_msg)
        if key in seen:
            continue
        seen.add(key)
        prefix = f"Warning [{warn.rule_id}]: " if warn.rule_id else "Warning: "
        print(f"{prefix}{safe_msg}")


def render_write_summary(
    summary: BatchSubmissionSummary,
    *,
    resource: str,
    output_format: str | None = None,
) -> None:
    """Render a :class:`BatchSubmissionSummary` and exit 1 when validation or jobs fail."""
    resolved_format = resolve_output_format(output_format)
    if summary.validation_report is not None and not summary.validation_report.is_valid:
        reg = _resolve_cli_study_registry(summary.study_key)
        if resolved_format == "json":
            emit_json([_summary_to_json_item(summary)], resource, status="failed")
        print_error(
            _redact_secrets(
                sanitize_diagnostic_text(summary.validation_report.format_summary(), registry=reg)
            )
        )
        if resolved_format != "json":
            _render_validation_warnings(summary)
        sys.exit(1)

    if not summary.all_successful:
        if resolved_format == "json":
            emit_json([_summary_to_json_item(summary)], resource, status="failed")
        elif summary.jobs:
            _render_committed_jobs_table(summary, resource=resource)
        print_error(f"Error: {_format_summary_failure_message(summary)}")
        if resolved_format != "json":
            for rec_line in format_bounded_record_error_lines(
                summary.record_errors,
                study_key=summary.study_key,
            ):
                print_error(rec_line)
        sys.exit(1)

    if resolved_format == "json":
        emit_json([_summary_to_json_item(summary)], resource, status="complete")
        return

    if summary.dry_run:
        if summary.validation_report is not None:
            msg = (
                f"Dry run succeeded for study '{summary.study_key}': "
                f"{summary.validation_report.valid_records} record(s) validated"
            )
        else:
            msg = (
                f"Dry run succeeded for study '{summary.study_key}': "
                f"{summary.total_records} record(s) checked (schema validation skipped)"
            )
        if summary.skipped_count:
            msg += f" ({summary.skipped_count} skipped)"
        print(f"{msg}. No HTTP write requests were sent.")
        _render_validation_warnings(summary)
        return

    if not summary.jobs:
        msg = f"No records submitted for study '{summary.study_key}'"
        if summary.skipped_count:
            msg += f" ({summary.skipped_count} already-enrolled skipped)"
        print(f"{msg}.")
        _render_validation_warnings(summary)
        return

    _render_committed_jobs_table(summary, resource=resource)
    _render_validation_warnings(summary)


def _extract_failure_summary(
    exc: Exception,
    *,
    study_key: str,
    dry_run: bool,
    skipped_count: int = 0,
    total_records: int = 0,
) -> BatchSubmissionSummary | None:
    """Extract or synthesize a partial :class:`BatchSubmissionSummary` from ``exc`` if present."""
    for attr in ("batch_summary", "partial_summary"):
        attached = getattr(exc, attr, None)
        if isinstance(attached, BatchSubmissionSummary):
            if skipped_count and not attached.skipped_count:
                attached.skipped_count = skipped_count
            return attached

    val_report = getattr(exc, "validation_report", None)
    if val_report is not None:
        return BatchSubmissionSummary(
            study_key=study_key,
            jobs=[],
            chunk_sizes=[],
            total_records=getattr(val_report, "total_records", total_records),
            skipped_count=skipped_count,
            dry_run=dry_run,
            validation_report=val_report,
            has_error=True,
        )

    if isinstance(exc, JobFailedError):
        return summary_from_job_failure(
            exc,
            study_key=study_key,
            total_records=total_records,
            skipped_count=skipped_count,
        )

    return None


def execute_cli_write(
    operation: Callable[[], BatchSubmissionSummary],
    *,
    study_key: str,
    resource: str,
    output_format: str | None = None,
    dry_run: bool = False,
    skipped_count: int | Callable[[], int] = 0,
    total_records: int | Callable[[], int] = 0,
) -> None:
    """Orchestrate a CLI write command, emitting structured partial/validation failures before exit 1."""
    resolved_format = resolve_output_format(output_format)
    try:
        summary = operation()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        resolved_skipped = skipped_count() if callable(skipped_count) else skipped_count
        resolved_total = total_records() if callable(total_records) else total_records
        partial = _extract_failure_summary(
            exc,
            study_key=study_key,
            dry_run=dry_run,
            skipped_count=resolved_skipped,
            total_records=resolved_total,
        )
        if partial is not None and (
            partial.validation_report is not None and not partial.validation_report.is_valid
        ):
            reg = _resolve_cli_study_registry(partial.study_key)
            if resolved_format == "json":
                emit_json([_summary_to_json_item(partial)], resource, status="failed")
            print_error(
                _redact_secrets(
                    sanitize_diagnostic_text(
                        partial.validation_report.format_summary(), registry=reg
                    )
                )
            )
            sys.exit(1)

        if partial is not None and (partial.jobs or partial.unsubmitted_chunks):
            if resolved_format == "json":
                emit_json([_summary_to_json_item(partial)], resource, status="failed")
            elif partial.jobs:
                _render_committed_jobs_table(partial, resource=resource)
            full_line, _ = _format_cli_write_exception(exc, partial=partial)
            print_error(full_line)
            if resolved_format != "json":
                for rec_line in format_bounded_record_error_lines(
                    partial.record_errors,
                    study_key=partial.study_key,
                ):
                    print_error(rec_line)
            sys.exit(1)

        if isinstance(exc, PathTraversalValidationError):
            raise

        if isinstance(exc, (ValidationError, ValueError, TypeError)):
            exit_cli_validation_error(
                exc,
                resource=resource,
                study_key=study_key,
                output_format=resolved_format,
            )

        if isinstance(exc, (JobFailedError, JobTimeoutError, ApiError)):
            exit_cli_write_error(
                exc,
                resource=resource,
                study_key=study_key,
                total_records=resolved_total,
                skipped_count=resolved_skipped,
                output_format=resolved_format,
            )

        raise

    render_write_summary(summary, resource=resource, output_format=resolved_format)


def exit_cli_validation_error(
    exc: Exception,
    *,
    resource: str = "validation_error",
    study_key: str | None = None,
    output_format: str | None = None,
) -> NoReturn:
    """Print a secret-redacted and PHI-masked CLI validation error, emit JSON if needed, and exit 1."""
    from imednet.core.context import resolve_active_study_sensitivity_registry

    reg = _resolve_cli_study_registry(study_key)
    if reg is None:
        reg = resolve_active_study_sensitivity_registry(study_key)
    redacted_msg = _redact_secrets(sanitize_diagnostic_text(str(exc), registry=reg))
    print_error(f"Validation Error: {redacted_msg}")
    if resolve_output_format(output_format) == "json":
        val_report = getattr(exc, "validation_report", None)
        diagnostic_item: dict[str, Any] = {
            "studyKey": study_key,
            "allSuccessful": False,
            "error": redacted_msg,
            "validationReport": (
                sanitize_diagnostic_payload(val_report.to_dict(), registry=reg)
                if val_report is not None and hasattr(val_report, "to_dict")
                else None
            ),
        }
        emit_json([diagnostic_item], resource, status="failed")
    sys.exit(1)


def exit_cli_write_error(
    exc: Exception,
    *,
    resource: str = "write_error",
    study_key: str | None = None,
    total_records: int = 0,
    skipped_count: int = 0,
    output_format: str | None = None,
) -> NoReturn:
    """Print redacted/PHI-masked batch or job failure diagnostics, emit JSON if needed, and exit 1."""
    effective_study_key = (
        study_key
        or getattr(getattr(exc, "partial_summary", None), "study_key", None)
        or getattr(getattr(exc, "batch_summary", None), "study_key", None)
        or ""
    )
    partial = _extract_failure_summary(
        exc,
        study_key=str(effective_study_key),
        dry_run=False,
        skipped_count=skipped_count,
        total_records=total_records,
    )
    full_line, _ = _format_cli_write_exception(exc, partial=partial)
    print_error(full_line)
    resolved_out_fmt = resolve_output_format(output_format)
    if resolved_out_fmt != "json" and partial is not None and partial.record_errors:
        for rec_line in format_bounded_record_error_lines(
            partial.record_errors,
            study_key=partial.study_key,
        ):
            print_error(rec_line)
    if (
        resolved_out_fmt == "json"
        and partial is not None
        and (partial.jobs or partial.unsubmitted_chunks or partial.validation_report is not None)
    ):
        emit_json([_summary_to_json_item(partial)], resource, status="failed")
    sys.exit(1)


_LAZY_BATCH_EXPORTS: frozenset[str] = frozenset(
    {
        "BatchFilteredBuilder",
        "BatchPayloadBuilder",
        "BatchProgressRunner",
        "prepare_write_cli_preflight",
        "run_cli_batch_write",
    }
)


def __getattr__(name: str) -> Any:
    """Lazily expose batch preflight and runner helpers from :mod:`._write_batch`."""
    if name in _LAZY_BATCH_EXPORTS:
        from . import _write_batch

        return getattr(_write_batch, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return module attributes including lazily re-exported batch helpers."""
    return sorted(set(globals()) | _LAZY_BATCH_EXPORTS)
