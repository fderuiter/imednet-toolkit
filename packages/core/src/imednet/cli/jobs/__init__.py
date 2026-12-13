"""CLI commands for monitoring background jobs."""

from __future__ import annotations

import argparse
import sys

from ...config import ResultResolutionPolicy, should_resolve_results
from ...sdk import ImednetSDK
from ...utils.job_poller import JobFailedError, JobTimeoutError
from ..decorators import validate_cli_path_segment, with_sdk
from ..utils import (
    fetching_status,
    simulation_mode_context,
)
from ..utils.args import (
    add_mask_phi_arg,
    add_output_format,
    add_simulation_arg,
    add_study_key_args,
    resolve_output_format,
    resolve_study_key,
)
from ..utils.diagnostics import (
    emit_cli_error,
    emit_cli_record_errors,
    format_cli_diagnostic_text,
)
from ..utils.export import (
    resolve_cli_sensitivity_registry,
    sanitize_cli_job,
)
from ..utils.output import display_list, emit_json
from ..utils.write_helpers import (
    _serialize_job_for_json,
    make_job_progress_callback,
)

JOB_SUMMARY_FIELDS: list[str] = [
    "batch_id",
    "job_id",
    "state",
    "date_created",
    "date_started",
    "date_finished",
]

JOB_RESOLVED_SUMMARY_FIELDS: list[str] = [
    *JOB_SUMMARY_FIELDS,
    "total_records",
    "successful_records",
    "failed_records",
    "result_error",
]


def _resolve_wait_results_flag(
    sdk: ImednetSDK,
    resolve_results: bool | None,
) -> bool:
    """Return whether ``jobs wait`` effectively resolves terminal ``resultUrl`` payloads."""
    policy = getattr(sdk, "result_resolution_policy", None)
    if not isinstance(policy, ResultResolutionPolicy):
        cfg = getattr(sdk, "config", None)
        cfg_policy = getattr(cfg, "result_resolution_policy", None)
        policy = (
            cfg_policy
            if isinstance(cfg_policy, ResultResolutionPolicy)
            else ResultResolutionPolicy.IF_RESULT_URL
        )
    return should_resolve_results(policy, resolve_results)


def setup_parser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Setup the parser for this module."""
    parser = subparsers.add_parser("jobs", help="Manage background jobs.")
    sub = parser.add_subparsers(dest="command")

    status_parser = sub.add_parser("status", help="Fetch a job's current status.")
    add_study_key_args(status_parser)
    status_parser.add_argument("batch_id", help="Job batch ID.")

    add_output_format(status_parser)
    add_simulation_arg(status_parser)
    add_mask_phi_arg(status_parser)

    @with_sdk
    def job_status(
        sdk: ImednetSDK,
        study_key: str,
        batch_id: str,
        output_format: str | None = None,
        mask_phi: bool = True,
    ) -> None:
        resolved_format = resolve_output_format(output_format)
        with fetching_status("job status", study_key):
            job = sdk.get_job(study_key, batch_id)
        rendered_job = sanitize_cli_job(
            job,
            study_key=study_key,
            mask_phi=mask_phi,
            sdk=sdk,
        )
        display_list(
            [rendered_job],
            "jobs",
            fields=JOB_SUMMARY_FIELDS,
            output_format=resolved_format,
            details=[rendered_job],
            interactive=False,
        )

    def _dispatch_job_status(args: argparse.Namespace) -> None:
        study_key = resolve_study_key(status_parser, args, required=True)
        assert study_key is not None
        validate_cli_path_segment(study_key, name="study_key")
        validate_cli_path_segment(args.batch_id, name="batch_id")
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            job_status(
                study_key=study_key,
                batch_id=args.batch_id,
                output_format=resolve_output_format(args.output_format),
                mask_phi=bool(getattr(args, "mask_phi", True)),
            )

    status_parser.set_defaults(func=_dispatch_job_status)

    wait_parser = sub.add_parser("wait", help="Wait for a job to reach a terminal state.")
    add_study_key_args(wait_parser)
    wait_parser.add_argument("batch_id", help="Job batch ID.")
    wait_parser.add_argument("--interval", type=int, default=5, help="Polling interval in seconds.")
    wait_parser.add_argument("--timeout", type=int, default=300, help="Maximum time to wait.")
    wait_parser.add_argument(
        "--resolve-results",
        dest="resolve_results",
        action="store_true",
        default=None,
        help="Force fetching and attaching terminal resultUrl payloads (overrides policy).",
    )
    wait_parser.add_argument(
        "--no-resolve-results",
        dest="resolve_results",
        action="store_false",
        help="Skip fetching terminal resultUrl payloads after polling completes (overrides policy).",
    )

    add_output_format(wait_parser)
    add_simulation_arg(wait_parser)
    add_mask_phi_arg(wait_parser)

    @with_sdk
    def job_wait(
        sdk: ImednetSDK,
        study_key: str,
        batch_id: str,
        interval: int,
        timeout: int,
        output_format: str | None = None,
        resolve_results: bool | None = None,
        mask_phi: bool = True,
    ) -> None:
        resolved_format = resolve_output_format(output_format)
        active_reg = resolve_cli_sensitivity_registry(
            study_key=study_key,
            mask_phi=mask_phi,
            sdk=sdk,
        )
        effective_resolve = _resolve_wait_results_flag(sdk, resolve_results)
        try:
            with fetching_status("job result", study_key) as status_ctrl:
                progress_cb = make_job_progress_callback(status_ctrl)
                if resolve_results is not None:
                    job = sdk.poll_job(
                        study_key,
                        batch_id,
                        interval=interval,
                        timeout=timeout,
                        on_progress=progress_cb,
                        resolve_results=resolve_results,
                    )
                else:
                    job = sdk.poll_job(
                        study_key,
                        batch_id,
                        interval=interval,
                        timeout=timeout,
                        on_progress=progress_cb,
                    )
        except JobFailedError as exc:
            if resolved_format == "json" or effective_resolve:
                rendered_failed = sanitize_cli_job(
                    exc.status,
                    study_key=study_key,
                    mask_phi=mask_phi,
                    sdk=sdk,
                    registry=active_reg,
                )
                if resolved_format == "json":
                    emit_json(
                        [
                            _serialize_job_for_json(
                                rendered_failed, study_key=study_key, registry=active_reg
                            )
                        ],
                        "jobs",
                        status="failed",
                    )
                else:
                    display_list(
                        [rendered_failed],
                        "jobs",
                        fields=JOB_RESOLVED_SUMMARY_FIELDS,
                        output_format=resolved_format,
                        details=[rendered_failed],
                        interactive=False,
                    )
            emit_cli_error(
                str(exc),
                prefix="Job Error",
                study_key=study_key,
                mask_phi=mask_phi,
                sdk=sdk,
                registry=active_reg,
            )
            if resolved_format != "json" and exc.record_errors:
                emit_cli_record_errors(
                    exc.record_errors,
                    study_key=study_key,
                    registry=active_reg,
                )
            sys.exit(1)
        except (JobTimeoutError, TimeoutError) as exc:
            redacted_msg = format_cli_diagnostic_text(
                str(exc),
                study_key=study_key,
                mask_phi=mask_phi,
                sdk=sdk,
                registry=active_reg,
            )
            if resolved_format == "json":
                emit_json(
                    [
                        {
                            "studyKey": study_key,
                            "batchId": batch_id,
                            "state": "TIMEOUT",
                            "error": redacted_msg,
                        }
                    ],
                    "jobs",
                    status="failed",
                )
            emit_cli_error(
                redacted_msg,
                prefix="Job Error",
                study_key=study_key,
                mask_phi=mask_phi,
                sdk=sdk,
                registry=active_reg,
            )
            sys.exit(1)

        rendered_job = sanitize_cli_job(
            job,
            study_key=study_key,
            mask_phi=mask_phi,
            sdk=sdk,
            registry=active_reg,
        )
        if resolved_format == "json":
            emit_json(
                [_serialize_job_for_json(rendered_job, study_key=study_key, registry=active_reg)],
                "jobs",
                status="complete",
            )
            return
        summary_fields = JOB_RESOLVED_SUMMARY_FIELDS if effective_resolve else JOB_SUMMARY_FIELDS
        display_list(
            [rendered_job],
            "jobs",
            fields=summary_fields,
            output_format=resolved_format,
            details=[rendered_job],
            interactive=False,
        )

    def _dispatch_job_wait(args: argparse.Namespace) -> None:
        study_key = resolve_study_key(wait_parser, args, required=True)
        assert study_key is not None
        validate_cli_path_segment(study_key, name="study_key")
        validate_cli_path_segment(args.batch_id, name="batch_id")
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            job_wait(
                study_key=study_key,
                batch_id=args.batch_id,
                interval=args.interval,
                timeout=args.timeout,
                output_format=resolve_output_format(args.output_format),
                resolve_results=getattr(args, "resolve_results", None),
                mask_phi=bool(getattr(args, "mask_phi", True)),
            )

    wait_parser.set_defaults(func=_dispatch_job_wait)
