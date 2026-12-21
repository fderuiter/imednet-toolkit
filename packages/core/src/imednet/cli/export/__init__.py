"""CLI commands for exporting data."""

from __future__ import annotations

import argparse
import getpass
import importlib.util
import math
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ...endpoints.records import RecordsEndpoint
from ...integrations._record_timestamp_bounds import (
    RECORD_TIMESTAMP_ATTRIBUTES,
    normalize_watermark_datetime,
)
from ...models.records import Record
from ...models.sdtm import validate_sdtm_domain
from ...sdk import ImednetSDK
from ...spi.models import PROFILE_REGISTRY
from ..decorators import cli_secret_context, validate_cli_path_segment, with_sdk
from ..utils import (
    add_no_interactive,
    add_record_data_filter_arg,
    add_simulation_arg,
    add_study_key_args,
    fetching_status,
    is_non_interactive,
    load_offline_schema,
    parse_filter_args,
    parse_record_data_filter,
    print_error,
    resolve_study_key,
    simulation_mode_context,
)

_SQL_ENV_VAR = "IMEDNET_SQL_CONNECTION_STRING"
_MONGODB_ENV_VAR = "IMEDNET_MONGODB_URI"
_NEO4J_ENV_VAR = "IMEDNET_NEO4J_PASSWORD"  # pragma: allowlist secret
_SNOWFLAKE_ENV_VAR = "IMEDNET_SNOWFLAKE_PASSWORD"  # pragma: allowlist secret


def _has_module_spec(module_name: str) -> bool:
    """Return True when *module_name* can be located without importing it."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _extract_uri_secrets(secret: str) -> tuple[str, ...]:
    """Return the full secret string plus any parsed URL password component for redaction."""
    secrets: list[str] = [secret]
    try:
        parsed = urlsplit(secret)
    except ValueError:
        return (secret,)
    if parsed.password:
        secrets.append(parsed.password)
        unquoted = unquote(parsed.password)
        if unquoted and unquoted != parsed.password:
            secrets.append(unquoted)
    return tuple(secrets)


def _resolve_export_secret(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    positional_value: str | None,
    env_var: str,
    target_label: str,
    credential_label: str = "password",
    stdin_flag: str = "--password-stdin",
    stdin_attr: str = "password_stdin",
) -> str:
    """Resolve an export sink secret via deprecated positional arg, stdin, env var, or getpass."""
    use_stdin = bool(getattr(args, stdin_attr, False))
    if use_stdin and positional_value is not None:
        parser.error(f"Cannot combine {stdin_flag} with a positional {credential_label} argument.")

    if positional_value is not None:
        print_error(
            f"Warning: Passing {target_label} {credential_label} as a positional CLI argument is deprecated "
            f"and exposes secrets in process listings; use {stdin_flag} or {env_var} instead."
        )
        return positional_value

    if use_stdin:
        stdin_value = sys.stdin.read().rstrip("\r\n")
        if not stdin_value:
            parser.error(
                f"No {credential_label} provided on stdin for {stdin_flag}. "
                f"Pipe the {target_label} {credential_label} or set {env_var}."
            )
        return stdin_value

    env_value = os.environ.get(env_var)
    if env_value:
        return env_value

    if bool(getattr(args, "no_interactive", False)) or is_non_interactive():
        parser.error(
            f"{target_label} {credential_label} is required in non-interactive mode. "
            f"Set {env_var} or pass {stdin_flag}."
        )

    try:
        prompted = getpass.getpass(f"{target_label} {credential_label}: ")
    except EOFError:
        prompted = ""
    if not prompted:
        parser.error(
            f"{target_label} {credential_label} is required. Set {env_var} or pass {stdin_flag}."
        )
    return prompted


def _add_export_study_args(parser: argparse.ArgumentParser) -> None:
    """Attach hybrid study key and simulation flags to an export subcommand."""
    add_study_key_args(parser)
    add_simulation_arg(parser)


def _resolve_export_study(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    """Resolve and validate study_key for an export subcommand."""
    study_key = resolve_study_key(parser, args, required=True)
    assert study_key is not None
    validate_cli_path_segment(study_key, name="study_key")
    return study_key


def _emit_export_summary(
    *,
    export_format: str,
    target: str | Path,
    record_count: Any,
) -> None:
    """Emit a single-line export completion summary or zero-record warning to stderr."""
    if isinstance(record_count, int) and not isinstance(record_count, bool):
        if record_count == 0:
            print_error(f"Warning: Exported 0 records ({export_format}) to {target}.")
            return
        noun = "record" if record_count == 1 else "records"
        print_error(f"Exported {record_count} {noun} ({export_format}) to {target}.")
        return
    print_error(f"Completed {export_format} export to {target}.")


def _add_streaming_export_args(
    parser: argparse.ArgumentParser,
    *,
    allow_sdtm_and_naming: bool = True,
) -> None:
    """Attach unified watermark, filtering, and checkpoint flags to an export subcommand."""
    parser.add_argument(
        "--since",
        dest="since",
        default=None,
        help="Export records modified on or after this ISO-8601 timestamp or date.",
    )
    parser.add_argument(
        "-f",
        "--filter",
        dest="filters",
        action="append",
        default=None,
        help=(
            "Server filter expression using =, ==, !=, <, <=, >, >= and ';' (AND) "
            "or ',' (OR) connectors (e.g. 'subjectKey==SUBJ-01'). Repeatable."
        ),
    )
    add_record_data_filter_arg(parser)
    parser.add_argument(
        "--incremental",
        action="store_true",
        default=False,
        help="Read and commit incremental high-water mark checkpoints via state ledger.",
    )
    parser.add_argument(
        "--include-deleted",
        action="store_true",
        default=False,
        help="Include voided (deleted=True) records in export output.",
    )
    parser.add_argument(
        "--stream-name",
        dest="stream_name",
        default=None,
        help="Optional checkpoint stream identifier.",
    )
    parser.add_argument(
        "--ledger-path",
        dest="ledger_path",
        type=Path,
        default=None,
        help="Optional file path for file-backed checkpoint state ledger.",
    )
    parser.add_argument(
        "--mask-phi",
        dest="mask_phi",
        action="store_true",
        default=True,
        help="Mask sensitive Subject PHI fields with ***MASKED*** (enabled by default).",
    )
    parser.add_argument(
        "--no-mask-phi",
        dest="mask_phi",
        action="store_false",
        help="Disable default PHI masking for authorized raw exports.",
    )
    parser.add_argument(
        "--quality-gate",
        dest="quality_gate_enabled",
        action="store_true",
        default=None,
        help="Enable opt-in pre-write Record schema readiness quality gate filtering (disabled by default).",
    )
    parser.add_argument(
        "--no-quality-gate",
        dest="quality_gate_enabled",
        action="store_false",
        help="Disable pre-write Record schema readiness quality gate filtering.",
    )
    parser.add_argument(
        "--min-readiness-score",
        dest="min_schema_readiness_score",
        type=float,
        default=None,
        help="Minimum Record schema readiness score (0-100) when quality gate is enabled.",
    )
    parser.add_argument(
        "--schema",
        dest="schema_source",
        default=None,
        help=(
            "Offline DataDictionary (.json, .xml, .csv, .zip, or directory) or 'api' "
            "for --quality-gate schema readiness scoring."
        ),
    )
    parser.add_argument(
        "--allow-schema-errors",
        dest="allow_schema_errors",
        action="store_true",
        default=False,
        help=(
            "Allow hard schema validation errors when --quality-gate is enabled and the "
            "record score meets --min-readiness-score."
        ),
    )
    parser.add_argument(
        "--as-sdtm",
        dest="as_sdtm",
        action="store_true",
        default=False,
        help=(
            "Transform exported study records into CDISC SDTM domain format."
            if allow_sdtm_and_naming
            else argparse.SUPPRESS
        ),
    )
    parser.add_argument(
        "--sdtm-domain",
        "--domain",
        dest="sdtm_domain",
        default=None,
        help=(
            (
                "Target CDISC SDTM domain code (e.g. AE, DM, VS, LB, CM, EX, MH, DV, DE, DD); "
                "implies --as-sdtm."
            )
            if allow_sdtm_and_naming
            else argparse.SUPPRESS
        ),
    )
    parser.add_argument(
        "--allow-custom-sdtm-domain",
        dest="allow_custom_sdtm_domain",
        action="store_true",
        default=False,
        help=(
            "Allow non-standard custom SDTM domain codes with --sdtm-domain."
            if allow_sdtm_and_naming
            else argparse.SUPPRESS
        ),
    )
    parser.add_argument(
        "--standards-profile",
        dest="standards_profile",
        choices=PROFILE_REGISTRY.list_profiles(),
        default=None,
        help="CDISC standards readiness profile evaluated across the study stream before writes.",
    )
    parser.add_argument(
        "--min-standards-score",
        dest="min_standards_score",
        type=float,
        default=None,
        help="Minimum study-wide CDISC StandardsReadinessValidator score (0-100) required before writes.",
    )
    parser.add_argument(
        "--unconfigured-domain-policy",
        dest="unconfigured_domain_policy",
        choices=["warn", "error", "ignore"],
        default=None,
        help=(
            "Policy for unmapped non-SDTM forms during study readiness checks "
            "(defaults to 'warn' when --sdtm-domain is omitted and 'error' when set)."
        ),
    )
    parser.add_argument(
        "--allow-standards-errors",
        dest="allow_standards_errors",
        action="store_true",
        default=False,
        help="Allow governed ERROR-severity standards violations when study score meets --min-standards-score.",
    )
    parser.add_argument(
        "--naming-convention",
        dest="naming_convention",
        choices=["snake_case", "camelCase", "sdtm"],
        default=None,
        help=(
            "Variable and metadata key naming convention when --as-sdtm is off."
            if allow_sdtm_and_naming
            else argparse.SUPPRESS
        ),
    )
    add_no_interactive(parser)


def _parse_export_filters(filters: list[str] | None) -> dict[str, Any] | str | None:
    """Validate and parse CLI ``--filter`` arguments against ``RecordsEndpoint`` allowlists."""
    if not filters:
        return None
    parsed = parse_filter_args(
        filters,
        model=Record,
        allowed_attributes=RecordsEndpoint.FILTER_ATTRIBUTES,
        disallow_study_key=True,
        multi_bound_attributes=RECORD_TIMESTAMP_ATTRIBUTES,
    )
    if (
        parsed is not None
        and len(parsed) == 1
        and "filter" in parsed
        and isinstance(parsed["filter"], str)
    ):
        return parsed["filter"]
    return parsed


def _validate_bounded_score(score: float, flag_name: str) -> float:
    """Validate that a CLI score threshold is finite and within [0, 100]."""
    if not math.isfinite(score) or score < 0.0 or score > 100.0:
        print_error(f"Error: {flag_name} must be a finite number between 0 and 100.")
        sys.exit(1)
    return score


def _extract_streaming_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """Extract non-default streaming/checkpoint options from parsed CLI args."""
    if getattr(args, "study_key", None) is not None:
        validate_cli_path_segment(args.study_key, name="study_key")
    opts: dict[str, Any] = {}
    since = getattr(args, "since", None)
    if since is not None:
        try:
            normalize_watermark_datetime(since)
        except ValueError as exc:
            print_error(f"Error: {exc}")
            sys.exit(1)
        opts["modified_since"] = since

    parsed_filter = _parse_export_filters(getattr(args, "filters", None))
    if parsed_filter is not None:
        opts["record_filter"] = parsed_filter

    record_data_filter = getattr(args, "record_data_filter", None)
    if record_data_filter is not None:
        validated_rdf = parse_record_data_filter(record_data_filter)
        if validated_rdf is not None:
            opts["record_data_filter"] = validated_rdf

    if getattr(args, "incremental", False):
        opts["incremental"] = True
    if getattr(args, "include_deleted", False):
        opts["include_deleted"] = True
    stream_name = getattr(args, "stream_name", None)
    if stream_name is not None:
        opts["stream_name"] = stream_name
    ledger_path = getattr(args, "ledger_path", None)
    if ledger_path is not None:
        opts["ledger_path"] = ledger_path
    if getattr(args, "mask_phi", True) is False:
        opts["mask_phi"] = False
    quality_gate = getattr(args, "quality_gate_enabled", None)
    if quality_gate is not None:
        opts["quality_gate_enabled"] = quality_gate
    min_readiness = getattr(args, "min_schema_readiness_score", None)
    if min_readiness is not None:
        opts["min_schema_readiness_score"] = _validate_bounded_score(
            min_readiness, "--min-readiness-score"
        )
    schema_source = getattr(args, "schema_source", None)
    has_schema_source = schema_source is not None and bool(str(schema_source).strip())
    if has_schema_source:
        cleaned_source = str(schema_source).strip()
        if cleaned_source.lower() != "api":
            try:
                opts["schema"] = load_offline_schema(
                    cleaned_source,
                    study_key=getattr(args, "study_key", None),
                )
            except ValueError as exc:
                print_error(f"Error: {exc}")
                sys.exit(1)
    allow_schema_errors = bool(getattr(args, "allow_schema_errors", False))
    if allow_schema_errors:
        opts["allow_schema_errors"] = True
    inactive_gate_flags: list[str] = []
    if min_readiness is not None:
        inactive_gate_flags.append("--min-readiness-score")
    if has_schema_source:
        inactive_gate_flags.append("--schema")
    if allow_schema_errors:
        inactive_gate_flags.append("--allow-schema-errors")
    if inactive_gate_flags and not quality_gate:
        flags_display = ", ".join(inactive_gate_flags)
        verb = "has" if len(inactive_gate_flags) == 1 else "have"
        print_error(f"Warning: {flags_display} {verb} no effect unless --quality-gate is enabled.")
    if getattr(args, "as_sdtm", False):
        opts["as_sdtm"] = True
    allow_custom_sdtm_domain = bool(getattr(args, "allow_custom_sdtm_domain", False))
    if allow_custom_sdtm_domain:
        opts["allow_custom_sdtm_domain"] = True
    sdtm_domain = getattr(args, "sdtm_domain", None)
    if sdtm_domain is not None:
        try:
            validated_domain = validate_sdtm_domain(
                sdtm_domain,
                allow_custom=allow_custom_sdtm_domain,
            )
        except ValueError as exc:
            print_error(f"Error: {exc}")
            sys.exit(1)
        opts["sdtm_domain"] = validated_domain
    standards_profile = getattr(args, "standards_profile", None)
    if standards_profile is not None:
        opts["standards_profile"] = standards_profile
    min_standards_score = getattr(args, "min_standards_score", None)
    if min_standards_score is not None:
        opts["min_standards_score"] = _validate_bounded_score(
            min_standards_score, "--min-standards-score"
        )
    unconfigured_domain_policy = getattr(args, "unconfigured_domain_policy", None)
    if unconfigured_domain_policy is not None:
        opts["unconfigured_domain_policy"] = unconfigured_domain_policy
    allow_standards_errors = bool(getattr(args, "allow_standards_errors", False))
    if allow_standards_errors:
        opts["allow_standards_errors"] = True
        if min_standards_score is None:
            print_error(
                "Warning: --allow-standards-errors has no effect unless --min-standards-score is set."
            )
    naming_convention = getattr(args, "naming_convention", None)
    if naming_convention is not None:
        opts["naming_convention"] = naming_convention
    return opts


def setup_parser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Setup the parser for this module."""
    parser = subparsers.add_parser("export", help="Export study data to various formats.")
    sub = parser.add_subparsers(dest="command")

    # parquet
    pq_parser = sub.add_parser("parquet", help="Export study records to a Parquet file.")
    _add_export_study_args(pq_parser)
    pq_parser.add_argument("path", type=Path, help="Destination Parquet file.")
    pq_parser.add_argument(
        "--use-labels",
        action="store_true",
        help="Use variable labels instead of names as column headers.",
    )
    _add_streaming_export_args(pq_parser)

    @with_sdk
    def export_parquet(
        sdk: ImednetSDK,
        /,
        study_key: str,
        path: Path,
        use_labels: bool = False,
        **stream_kwargs: Any,
    ) -> None:
        if importlib.util.find_spec("pyarrow") is None:
            print_error(
                "Error: pyarrow is required for Parquet export. Install with \"pip install 'imednet[export]'\"."
            )
            sys.exit(1)
        from .. import export_to_parquet

        with fetching_status("records for Parquet export", study_key):
            count = export_to_parquet(
                sdk,
                study_key,
                str(path),
                use_labels_as_columns=use_labels,
                **stream_kwargs,
            )
        _emit_export_summary(export_format="Parquet", target=path, record_count=count)

    def _dispatch_pq(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(pq_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_parquet(
                study_key=study_key,
                path=args.path,
                use_labels=args.use_labels,
                **stream_kwargs,
            )

    pq_parser.set_defaults(func=_dispatch_pq)

    # csv
    csv_parser = sub.add_parser("csv", help="Export study records to a CSV file.")
    _add_export_study_args(csv_parser)
    csv_parser.add_argument("path", type=Path, help="Destination CSV file.")
    csv_parser.add_argument(
        "--use-labels",
        action="store_true",
        help="Use variable labels instead of names as column headers.",
    )
    _add_streaming_export_args(csv_parser)

    @with_sdk
    def export_csv(
        sdk: ImednetSDK,
        /,
        study_key: str,
        path: Path,
        use_labels: bool = False,
        **stream_kwargs: Any,
    ) -> None:
        if importlib.util.find_spec("pandas") is None:
            print_error(
                'Error: pandas is required for CSV export. Install with: pip install "imednet[export]"'
            )
            sys.exit(1)
        from .. import export_to_csv

        with fetching_status("records for CSV export", study_key):
            count = export_to_csv(
                sdk,
                study_key,
                str(path),
                use_labels_as_columns=use_labels,
                **stream_kwargs,
            )
        _emit_export_summary(export_format="CSV", target=path, record_count=count)

    def _dispatch_csv(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(csv_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_csv(
                study_key=study_key,
                path=args.path,
                use_labels=args.use_labels,
                **stream_kwargs,
            )

    csv_parser.set_defaults(func=_dispatch_csv)

    # excel
    xl_parser = sub.add_parser("excel", help="Export study records to an Excel workbook.")
    _add_export_study_args(xl_parser)
    xl_parser.add_argument("path", type=Path, help="Destination Excel workbook.")
    xl_parser.add_argument(
        "--use-labels",
        action="store_true",
        help="Use variable labels instead of names as column headers.",
    )
    _add_streaming_export_args(xl_parser)

    @with_sdk
    def export_excel(
        sdk: ImednetSDK,
        /,
        study_key: str,
        path: Path,
        use_labels: bool = False,
        **stream_kwargs: Any,
    ) -> None:
        if (
            importlib.util.find_spec("pandas") is None
            or importlib.util.find_spec("openpyxl") is None
        ):
            print_error(
                'Error: pandas and openpyxl are required for Excel export. Install with: pip install "imednet[export]"'
            )
            sys.exit(1)
        from .. import export_to_excel

        with fetching_status("records for Excel export", study_key):
            count = export_to_excel(
                sdk,
                study_key,
                str(path),
                use_labels_as_columns=use_labels,
                **stream_kwargs,
            )
        _emit_export_summary(export_format="Excel", target=path, record_count=count)

    def _dispatch_xl(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(xl_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_excel(
                study_key=study_key,
                path=args.path,
                use_labels=args.use_labels,
                **stream_kwargs,
            )

    xl_parser.set_defaults(func=_dispatch_xl)

    # json
    json_parser = sub.add_parser("json", help="Export study records to a JSON file.")
    _add_export_study_args(json_parser)
    json_parser.add_argument("path", type=Path, help="Destination JSON file.")
    json_parser.add_argument(
        "--use-labels",
        action="store_true",
        help="Use variable labels instead of names as column headers.",
    )
    json_parser.add_argument(
        "--hierarchical",
        action="store_true",
        help="Export nested hierarchical tree structure.",
    )
    _add_streaming_export_args(json_parser)

    @with_sdk
    def export_json_cmd(
        sdk: ImednetSDK,
        /,
        study_key: str,
        path: Path,
        use_labels: bool = False,
        hierarchical: bool = False,
        **stream_kwargs: Any,
    ) -> None:
        from .. import export_to_json

        with fetching_status("records for JSON export", study_key):
            count = export_to_json(
                sdk,
                study_key,
                str(path),
                use_labels_as_columns=use_labels,
                hierarchical=hierarchical,
                **stream_kwargs,
            )
        _emit_export_summary(export_format="JSON", target=path, record_count=count)

    def _dispatch_json(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(json_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        if args.hierarchical and (
            stream_kwargs.get("as_sdtm") or stream_kwargs.get("sdtm_domain") is not None
        ):
            print_error(
                "Error: --hierarchical JSON export cannot be combined with --as-sdtm or --sdtm-domain."
            )
            sys.exit(1)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_json_cmd(
                study_key=study_key,
                path=args.path,
                use_labels=args.use_labels,
                hierarchical=args.hierarchical,
                **stream_kwargs,
            )

    json_parser.set_defaults(func=_dispatch_json)

    # odm
    odm_parser = sub.add_parser(
        "odm",
        help="Export study metadata, clinical data, audit records, and annotations to CDISC ODM 1.3.2 XML.",
    )
    _add_export_study_args(odm_parser)
    odm_parser.add_argument("path", type=Path, help="Destination ODM 1.3.2 XML file.")
    odm_parser.add_argument(
        "--vars", dest="vars_", help="Comma-separated list of variable names to include."
    )
    odm_parser.add_argument("--forms", help="Comma-separated list of form IDs to include.")
    odm_parser.add_argument(
        "--no-audit-trail",
        dest="include_audit_trail",
        action="store_false",
        default=True,
        help="Omit RecordRevision <AuditRecord> elements from the ODM snapshot.",
    )
    odm_parser.add_argument(
        "--no-annotations",
        dest="include_annotations",
        action="store_false",
        default=True,
        help="Omit Query <Annotation> elements from the ODM snapshot.",
    )
    odm_parser.add_argument(
        "--file-oid",
        dest="file_oid",
        default=None,
        help="Optional deterministic ODM FileOID header value.",
    )
    odm_parser.add_argument(
        "--creation-datetime",
        dest="creation_datetime",
        default=None,
        help="Optional deterministic ISO-8601 CreationDateTime header value.",
    )
    _add_streaming_export_args(odm_parser, allow_sdtm_and_naming=False)

    @with_sdk
    def export_odm_cmd(
        sdk: ImednetSDK,
        /,
        study_key: str,
        path: Path,
        vars_: str | None = None,
        forms: str | None = None,
        include_audit_trail: bool = True,
        include_annotations: bool = True,
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        **stream_kwargs: Any,
    ) -> None:
        from .. import export_to_odm

        var_list = [v.strip() for v in vars_.split(",")] if vars_ else None
        form_list = [int(f.strip()) for f in forms.split(",")] if forms else None
        if file_oid is not None:
            stream_kwargs["file_oid"] = file_oid
        if creation_datetime is not None:
            stream_kwargs["creation_datetime"] = creation_datetime
        with fetching_status("records for CDISC ODM 1.3.2 export", study_key):
            count = export_to_odm(
                sdk,
                study_key,
                str(path),
                variable_whitelist=var_list,
                form_whitelist=form_list,
                include_audit_trail=include_audit_trail,
                include_annotations=include_annotations,
                **stream_kwargs,
            )
        _emit_export_summary(export_format="CDISC ODM", target=path, record_count=count)

    def _dispatch_odm(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(odm_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        unsupported_odm_flags: list[str] = []
        if stream_kwargs.get("as_sdtm"):
            unsupported_odm_flags.append("--as-sdtm")
        if stream_kwargs.get("sdtm_domain") is not None:
            unsupported_odm_flags.append("--sdtm-domain")
        if stream_kwargs.get("allow_custom_sdtm_domain"):
            unsupported_odm_flags.append("--allow-custom-sdtm-domain")
        if stream_kwargs.get("naming_convention") is not None:
            unsupported_odm_flags.append("--naming-convention")
        if unsupported_odm_flags:
            joined_flags = ", ".join(unsupported_odm_flags)
            print_error(
                f"Error: CDISC ODM 1.3.2 export does not support SDTM or naming convention "
                f"options ({joined_flags})."
            )
            sys.exit(1)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_odm_cmd(
                study_key=study_key,
                path=args.path,
                vars_=args.vars_,
                forms=args.forms,
                include_audit_trail=args.include_audit_trail,
                include_annotations=args.include_annotations,
                file_oid=args.file_oid,
                creation_datetime=args.creation_datetime,
                **stream_kwargs,
            )

    odm_parser.set_defaults(func=_dispatch_odm)

    # dataset-json
    dsj_parser = sub.add_parser(
        "dataset-json",
        aliases=["dataset_json"],
        help="Export study clinical datasets to CDISC Dataset-JSON v1.1.",
    )
    _add_export_study_args(dsj_parser)
    dsj_parser.add_argument(
        "path",
        type=Path,
        help="Destination Dataset-JSON v1.1 directory or single-dataset .json file.",
    )
    dsj_parser.add_argument(
        "--use-labels",
        action="store_true",
        help="Use variable labels instead of names as item names.",
    )
    dsj_parser.add_argument(
        "--vars", dest="vars_", help="Comma-separated list of variable names to include."
    )
    dsj_parser.add_argument("--forms", help="Comma-separated list of form IDs to include.")
    dsj_parser.add_argument(
        "--form-key",
        dest="form_key",
        default=None,
        help="Optional formKey to export a single CDASH Form dataset.",
    )
    dsj_parser.add_argument(
        "--file-oid",
        dest="file_oid",
        default=None,
        help="Optional deterministic Dataset-JSON fileOID header value.",
    )
    dsj_parser.add_argument(
        "--creation-datetime",
        dest="creation_datetime",
        default=None,
        help="Optional deterministic ISO-8601 creationDateTime header value.",
    )
    _add_streaming_export_args(dsj_parser)

    @with_sdk
    def export_dataset_json_cmd(
        sdk: ImednetSDK,
        /,
        study_key: str,
        path: Path,
        use_labels: bool = False,
        vars_: str | None = None,
        forms: str | None = None,
        form_key: str | None = None,
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        **stream_kwargs: Any,
    ) -> None:
        from .. import export_to_dataset_json

        var_list = [v.strip() for v in vars_.split(",")] if vars_ else None
        form_list = [int(f.strip()) for f in forms.split(",")] if forms else None
        if form_key is not None:
            stream_kwargs["form_key"] = form_key
        if file_oid is not None:
            stream_kwargs["file_oid"] = file_oid
        if creation_datetime is not None:
            stream_kwargs["creation_datetime"] = creation_datetime
        with fetching_status("records for CDISC Dataset-JSON v1.1 export", study_key):
            count = export_to_dataset_json(
                sdk,
                study_key,
                str(path),
                use_labels_as_columns=use_labels,
                variable_whitelist=var_list,
                form_whitelist=form_list,
                **stream_kwargs,
            )
        _emit_export_summary(export_format="Dataset-JSON", target=path, record_count=count)

    def _dispatch_dataset_json(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(dsj_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_dataset_json_cmd(
                study_key=study_key,
                path=args.path,
                use_labels=args.use_labels,
                vars_=args.vars_,
                forms=args.forms,
                form_key=args.form_key,
                file_oid=args.file_oid,
                creation_datetime=args.creation_datetime,
                **stream_kwargs,
            )

    dsj_parser.set_defaults(func=_dispatch_dataset_json)

    # duckdb
    ddb_parser = sub.add_parser("duckdb", help="Export study records to a DuckDB table.")
    _add_export_study_args(ddb_parser)
    ddb_parser.add_argument("table_name", help="Destination DuckDB table name.")
    ddb_parser.add_argument("db_path", type=Path, help="Path to DuckDB database file.")
    ddb_parser.add_argument(
        "--vars", dest="vars_", help="Comma-separated list of variable names to include."
    )
    ddb_parser.add_argument("--forms", help="Comma-separated list of form IDs to include.")
    ddb_parser.add_argument(
        "--use-labels",
        action="store_true",
        help="Use variable labels instead of names as column headers.",
    )
    _add_streaming_export_args(ddb_parser)

    @with_sdk
    def export_duckdb(
        sdk: ImednetSDK,
        /,
        study_key: str,
        table_name: str,
        db_path: Path,
        vars_: str | None = None,
        forms: str | None = None,
        use_labels: bool = False,
        **stream_kwargs: Any,
    ) -> None:
        if importlib.util.find_spec("duckdb") is None:
            print_error(
                "Error: duckdb is required for DuckDB export. Install with \"pip install 'imednet[duckdb]'\""
            )
            sys.exit(1)
        from ...integrations.export import _validate_duckdb_identifier

        try:
            _validate_duckdb_identifier(table_name)
        except ValueError as exc:
            print_error(f"Error: {exc}")
            sys.exit(1)

        from .. import export_to_duckdb

        var_list = [v.strip() for v in vars_.split(",")] if vars_ else None
        form_list = [int(f.strip()) for f in forms.split(",")] if forms else None
        with fetching_status("records for DuckDB export", study_key):
            count = export_to_duckdb(
                sdk,
                study_key,
                str(db_path),
                table_name,
                use_labels_as_columns=use_labels,
                variable_whitelist=var_list,
                form_whitelist=form_list,
                **stream_kwargs,
            )
        _emit_export_summary(
            export_format="DuckDB",
            target=f"{db_path} (table {table_name})",
            record_count=count,
        )

    def _dispatch_ddb(args: argparse.Namespace) -> None:
        study_key = _resolve_export_study(ddb_parser, args)
        stream_kwargs = _extract_streaming_kwargs(args)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            export_duckdb(
                study_key=study_key,
                table_name=args.table_name,
                db_path=args.db_path,
                vars_=args.vars_,
                forms=args.forms,
                use_labels=args.use_labels,
                **stream_kwargs,
            )

    ddb_parser.set_defaults(func=_dispatch_ddb)

    # sql
    sql_parser = sub.add_parser("sql", help="Export study records to a SQL table.")
    _add_export_study_args(sql_parser)
    sql_parser.add_argument("table", help="Destination table name.")
    sql_parser.add_argument(
        "connection_string",
        nargs="?",
        default=None,
        help=(
            "Deprecated positional SQL connection string. "
            f"Prefer --connection-string-stdin or {_SQL_ENV_VAR}."
        ),
    )
    sql_parser.add_argument(
        "--connection-string-stdin",
        action="store_true",
        default=False,
        help="Read the SQL connection string from stdin.",
    )
    sql_parser.add_argument(
        "--single-table",
        action="store_true",
        help="Store all records in a single table even when using SQLite.",
    )
    sql_parser.add_argument(
        "--long-format", action="store_true", help="Export normalized long-format table."
    )
    sql_parser.add_argument(
        "--vars", dest="vars_", help="Comma-separated list of variable names to include."
    )
    sql_parser.add_argument("--forms", help="Comma-separated list of form IDs to include.")
    _add_streaming_export_args(sql_parser)

    def _is_sqlite_connection(connection_string: str) -> bool:
        from sqlalchemy import create_engine

        engine = create_engine(connection_string)
        try:
            return bool(getattr(getattr(engine, "dialect", None), "name", None) == "sqlite")
        finally:
            dispose = getattr(engine, "dispose", None)
            if callable(dispose):
                dispose()

    @with_sdk
    def export_sql(
        sdk: ImednetSDK,
        /,
        study_key: str,
        table: str,
        connection_string: str,
        single_table: bool = False,
        long_format: bool = False,
        vars_: str | None = None,
        forms: str | None = None,
        **stream_kwargs: Any,
    ) -> None:
        if importlib.util.find_spec("sqlalchemy") is None:
            print_error(
                'Error: SQLAlchemy is required for SQL export. Install with: pip install "imednet[export]"'
            )
            sys.exit(1)

        from .. import export_to_long_sql, export_to_sql, export_to_sql_by_form

        var_list = [v.strip() for v in vars_.split(",")] if vars_ else None
        form_list = [int(f.strip()) for f in forms.split(",")] if forms else None
        summary_target = f"table {table}"
        with fetching_status("records for SQL export", study_key):
            if long_format:
                long_kwargs: dict[str, Any] = dict(stream_kwargs)
                if var_list is not None:
                    long_kwargs["variable_whitelist"] = var_list
                if form_list is not None:
                    long_kwargs["form_whitelist"] = form_list
                count = export_to_long_sql(sdk, study_key, table, connection_string, **long_kwargs)
            elif not single_table and _is_sqlite_connection(connection_string):
                summary_target = "SQLite per-form tables"
                count = export_to_sql_by_form(
                    sdk,
                    study_key,
                    connection_string,
                    variable_whitelist=var_list,
                    form_whitelist=form_list,
                    **stream_kwargs,
                )
            else:
                count = export_to_sql(
                    sdk,
                    study_key,
                    table,
                    connection_string,
                    variable_whitelist=var_list,
                    form_whitelist=form_list,
                    **stream_kwargs,
                )
        _emit_export_summary(export_format="SQL", target=summary_target, record_count=count)

    def _dispatch_sql(args: argparse.Namespace) -> None:
        table = args.table
        positional_connection_string: str | None = args.connection_string
        flag_study = getattr(args, "study_key_flag", None)
        pos_study = getattr(args, "study_key", None)
        if (
            flag_study
            and pos_study
            and positional_connection_string is None
            and pos_study != flag_study
        ):
            table, positional_connection_string = pos_study, args.table
            args.study_key = None

        study_key = _resolve_export_study(sql_parser, args)
        connection_string = _resolve_export_secret(
            sql_parser,
            args,
            positional_value=positional_connection_string,
            env_var=_SQL_ENV_VAR,
            target_label="SQL",
            credential_label="connection string",
            stdin_flag="--connection-string-stdin",
            stdin_attr="connection_string_stdin",
        )
        stream_kwargs = _extract_streaming_kwargs(args)
        with (
            cli_secret_context(*_extract_uri_secrets(connection_string)),
            simulation_mode_context(bool(getattr(args, "simulation", False))),
        ):
            export_sql(
                study_key=study_key,
                table=table,
                connection_string=connection_string,
                single_table=args.single_table,
                long_format=args.long_format,
                vars_=args.vars_,
                forms=args.forms,
                **stream_kwargs,
            )

    sql_parser.set_defaults(func=_dispatch_sql)

    # mongodb
    m_parser = sub.add_parser("mongodb", help="Export study records to MongoDB document envelopes.")
    _add_export_study_args(m_parser)
    m_parser.add_argument("database", help="MongoDB database name.")
    m_parser.add_argument("collection", help="MongoDB collection name.")
    m_parser.add_argument(
        "_legacy_collection",
        nargs="?",
        default=None,
        metavar="collection",
        help=argparse.SUPPRESS,
    )
    m_parser.add_argument(
        "--uri-stdin",
        action="store_true",
        default=False,
        help="Read the MongoDB connection URI from stdin.",
    )
    m_parser.add_argument("--batch-size", type=int, default=500, help="Records per batch.")
    m_parser.add_argument(
        "--insert-only",
        action="store_false",
        dest="upsert",
        help="Use insert-only mode instead of idempotent upserts.",
    )
    _add_streaming_export_args(m_parser)

    @with_sdk
    def export_mongodb(
        sdk: ImednetSDK,
        /,
        study_key: str,
        uri: str,
        database: str,
        collection: str,
        batch_size: int = 500,
        upsert: bool = True,
        **stream_kwargs: Any,
    ) -> None:
        if importlib.util.find_spec("pymongo") is None:
            print_error(
                "Error: pymongo is required for MongoDB export. Install with \"pip install 'imednet[mongodb]'\""
            )
            sys.exit(1)
        assert sdk.sinks is not None
        cfg = sdk.sinks.MongoDbSinkConfig(
            study_key=study_key,
            uri=uri,
            database=database,
            collection=collection,
            batch_size=batch_size,
            idempotent=upsert,
            **stream_kwargs,
        )
        with fetching_status("records for MongoDB export", study_key):
            count = sdk.sinks.export_to_mongodb(study_key, config=cfg)
        _emit_export_summary(
            export_format="MongoDB",
            target=f"{database}.{collection}",
            record_count=count,
        )

    def _dispatch_mongodb(args: argparse.Namespace) -> None:
        positional_uri: str | None = None
        database = args.database
        collection = args.collection
        legacy_collection: str | None = getattr(args, "_legacy_collection", None)
        flag_study = getattr(args, "study_key_flag", None)
        pos_study = getattr(args, "study_key", None)
        if legacy_collection is not None:
            positional_uri = args.database
            database = args.collection
            collection = legacy_collection
        elif flag_study and pos_study and pos_study != flag_study:
            positional_uri = pos_study
            args.study_key = None

        study_key = _resolve_export_study(m_parser, args)
        uri = _resolve_export_secret(
            m_parser,
            args,
            positional_value=positional_uri,
            env_var=_MONGODB_ENV_VAR,
            target_label="MongoDB",
            credential_label="connection URI",
            stdin_flag="--uri-stdin",
            stdin_attr="uri_stdin",
        )
        stream_kwargs = _extract_streaming_kwargs(args)
        with (
            cli_secret_context(*_extract_uri_secrets(uri)),
            simulation_mode_context(bool(getattr(args, "simulation", False))),
        ):
            export_mongodb(
                study_key=study_key,
                uri=uri,
                database=database,
                collection=collection,
                batch_size=args.batch_size,
                upsert=args.upsert,
                **stream_kwargs,
            )

    m_parser.set_defaults(func=_dispatch_mongodb)

    # neo4j
    n_parser = sub.add_parser(
        "neo4j", help="Export study records to Neo4j nodes and relationships."
    )
    _add_export_study_args(n_parser)
    n_parser.add_argument("uri", help="Neo4j URI.")
    n_parser.add_argument("username", help="Neo4j username.")
    n_parser.add_argument(
        "password",
        nargs="?",
        default=None,
        help=(
            f"Deprecated positional Neo4j password. Prefer --password-stdin or {_NEO4J_ENV_VAR}."
        ),
    )
    n_parser.add_argument(
        "--password-stdin",
        action="store_true",
        default=False,
        help="Read the Neo4j password from stdin.",
    )
    n_parser.add_argument("--database", default="neo4j", help="Neo4j database name.")
    n_parser.add_argument("--batch-size", type=int, default=500, help="Records per batch.")
    n_parser.add_argument(
        "--create-only",
        action="store_false",
        dest="merge",
        help="Use CREATE-only writes instead of idempotent MERGE.",
    )
    _add_streaming_export_args(n_parser)

    @with_sdk
    def export_neo4j(
        sdk: ImednetSDK,
        /,
        study_key: str,
        uri: str,
        username: str,
        password: str,
        database: str = "neo4j",
        batch_size: int = 500,
        merge: bool = True,
        **stream_kwargs: Any,
    ) -> None:
        if importlib.util.find_spec("neo4j") is None:
            print_error(
                "Error: neo4j is required for Neo4j export. Install with \"pip install 'imednet[neo4j]'\""
            )
            sys.exit(1)
        assert sdk.sinks is not None
        cfg = sdk.sinks.Neo4jSinkConfig(
            study_key=study_key,
            uri=uri,
            auth=(username, password),
            batch_size=batch_size,
            idempotent=merge,
            database=database,
            **stream_kwargs,
        )
        with fetching_status("records for Neo4j export", study_key):
            count = sdk.sinks.export_to_neo4j(study_key, config=cfg)
        _emit_export_summary(
            export_format="Neo4j",
            target=f"database {database}",
            record_count=count,
        )

    def _dispatch_neo4j(args: argparse.Namespace) -> None:
        uri = args.uri
        username = args.username
        positional_password: str | None = args.password
        flag_study = getattr(args, "study_key_flag", None)
        pos_study = getattr(args, "study_key", None)
        if flag_study and pos_study and positional_password is None and pos_study != flag_study:
            uri, username, positional_password = pos_study, args.uri, args.username
            args.study_key = None

        study_key = _resolve_export_study(n_parser, args)
        password = _resolve_export_secret(
            n_parser,
            args,
            positional_value=positional_password,
            env_var=_NEO4J_ENV_VAR,
            target_label="Neo4j",
        )
        stream_kwargs = _extract_streaming_kwargs(args)
        with (
            cli_secret_context(password),
            simulation_mode_context(bool(getattr(args, "simulation", False))),
        ):
            export_neo4j(
                study_key=study_key,
                uri=uri,
                username=username,
                password=password,
                database=args.database,
                batch_size=args.batch_size,
                merge=args.merge,
                **stream_kwargs,
            )

    n_parser.set_defaults(func=_dispatch_neo4j)

    # snowflake
    s_parser = sub.add_parser(
        "snowflake", help="Export study records to Snowflake using staged Parquet + COPY INTO."
    )
    _add_export_study_args(s_parser)
    s_parser.add_argument("account", help="Snowflake account identifier.")
    s_parser.add_argument("user", help="Snowflake username.")
    s_parser.add_argument("database", help="Target Snowflake database.")
    s_parser.add_argument("schema", help="Target Snowflake schema.")
    s_parser.add_argument("warehouse", help="Snowflake warehouse.")
    s_parser.add_argument("stage", help="Internal stage name.")
    s_parser.add_argument("table", help="Target table name.")
    s_parser.add_argument(
        "_legacy_table",
        nargs="?",
        default=None,
        metavar="table",
        help=argparse.SUPPRESS,
    )
    s_parser.add_argument(
        "--password-stdin",
        action="store_true",
        default=False,
        help="Read the Snowflake password from stdin.",
    )
    s_parser.add_argument("--stage-prefix", default="imednet", help="Path prefix in stage.")
    s_parser.add_argument(
        "--local-staging-dir",
        type=Path,
        default=None,
        help="Local directory for staged Parquet files.",
    )
    s_parser.add_argument(
        "--manifest-path", type=Path, default=None, help="Optional JSONL manifest output path."
    )
    s_parser.add_argument("--batch-size", type=int, default=500, help="Records per batch.")
    s_parser.add_argument(
        "--force-reload",
        action="store_false",
        dest="idempotent",
        help="Force reloading already-loaded files.",
    )
    _add_streaming_export_args(s_parser)

    @with_sdk
    def export_snowflake(
        sdk: ImednetSDK,
        /,
        study_key: str,
        account: str,
        user: str,
        password: str,
        database: str,
        schema: str,
        warehouse: str,
        stage: str,
        table: str,
        stage_prefix: str = "imednet",
        local_staging_dir: Path | None = None,
        manifest_path: Path | None = None,
        batch_size: int = 500,
        idempotent: bool = True,
        **stream_kwargs: Any,
    ) -> None:
        if not _has_module_spec("snowflake.connector") or not _has_module_spec("pyarrow"):
            print_error(
                "Error: snowflake-connector-python and pyarrow are required for Snowflake export. Install with \"pip install 'imednet[snowflake]'\""
            )
            sys.exit(1)
        assert sdk.sinks is not None
        cfg = sdk.sinks.SnowflakeSinkConfig(
            study_key=study_key,
            account=account,
            user=user,
            password=password,
            database=database,
            schema=schema,
            warehouse=warehouse,
            stage=stage,
            table=table,
            stage_prefix=stage_prefix,
            local_staging_dir=local_staging_dir,
            manifest_path=manifest_path,
            batch_size=batch_size,
            idempotent=idempotent,
            **stream_kwargs,
        )
        with fetching_status("records for Snowflake export", study_key):
            count = sdk.sinks.export_to_snowflake(study_key, config=cfg)
        _emit_export_summary(
            export_format="Snowflake",
            target=f"{database}.{schema}.{table}",
            record_count=count,
        )

    def _dispatch_snowflake(args: argparse.Namespace) -> None:
        account = args.account
        user = args.user
        positional_password: str | None = None
        database = args.database
        schema = args.schema
        warehouse = args.warehouse
        stage = args.stage
        table = args.table
        legacy_table: str | None = getattr(args, "_legacy_table", None)
        flag_study = getattr(args, "study_key_flag", None)
        pos_study = getattr(args, "study_key", None)
        if legacy_table is not None:
            positional_password = args.database
            database = args.schema
            schema = args.warehouse
            warehouse = args.stage
            stage = args.table
            table = legacy_table
        elif flag_study and pos_study and pos_study != flag_study:
            account = pos_study
            user = args.account
            positional_password = args.user
            args.study_key = None

        study_key = _resolve_export_study(s_parser, args)
        password = _resolve_export_secret(
            s_parser,
            args,
            positional_value=positional_password,
            env_var=_SNOWFLAKE_ENV_VAR,
            target_label="Snowflake",
        )
        stream_kwargs = _extract_streaming_kwargs(args)
        validation_schema = stream_kwargs.pop("schema", None)
        if validation_schema is not None:
            extra_opts = dict(stream_kwargs.pop("extra", None) or {})
            extra_opts["validation_schema"] = validation_schema
            stream_kwargs["extra"] = extra_opts
        with (
            cli_secret_context(password),
            simulation_mode_context(bool(getattr(args, "simulation", False))),
        ):
            export_snowflake(
                study_key=study_key,
                account=account,
                user=user,
                password=password,
                database=database,
                schema=schema,
                warehouse=warehouse,
                stage=stage,
                table=table,
                stage_prefix=args.stage_prefix,
                local_staging_dir=args.local_staging_dir,
                manifest_path=args.manifest_path,
                batch_size=args.batch_size,
                idempotent=args.idempotent,
                **stream_kwargs,
            )

    s_parser.set_defaults(func=_dispatch_snowflake)
