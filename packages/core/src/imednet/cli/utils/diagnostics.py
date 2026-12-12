"""Shared CLI diagnostic formatting and stderr emission helpers.

Ensures warnings, errors, and bounded per-record failure lines are consistently
secret-redacted, PHI-masked, and routed to ``stderr`` across both write commands
and ``imednet jobs wait`` without leaking diagnostics to ``stdout``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from imednet.utils.job_poller import format_record_error_line
from imednet.utils.security import (
    SensitivityRegistry,
    build_study_sensitivity_registry,
    sanitize_diagnostic_text,
)

from ..decorators import _redact_secrets
from .output import print_error

MAX_DISPLAYED_RECORD_ERRORS = 10


def resolve_cli_study_registry(study_key: str | None) -> SensitivityRegistry | None:
    """Build a study-scoped SensitivityRegistry including configured custom PHI fields."""
    if not study_key or not str(study_key).strip():
        return None
    try:
        from .export import resolve_cli_phi_fields

        phi_fields = resolve_cli_phi_fields(str(study_key).strip())
        return build_study_sensitivity_registry(phi_fields)
    except Exception:
        return None


def format_cli_diagnostic_text(
    text: str,
    *,
    study_key: str | None = None,
    mask_phi: bool = True,
    sdk: Any = None,
    registry: SensitivityRegistry | None = None,
) -> str:
    """Return secret-redacted and PHI-sanitized diagnostic text for CLI stderr output."""
    if sdk is not None or not mask_phi:
        from .export import sanitize_cli_diagnostic_text

        return sanitize_cli_diagnostic_text(
            text,
            study_key=study_key,
            mask_phi=mask_phi,
            sdk=sdk,
            registry=registry,
        )
    reg = registry if registry is not None else resolve_cli_study_registry(study_key)
    return _redact_secrets(sanitize_diagnostic_text(text, registry=reg))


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
    reg = registry if registry is not None else resolve_cli_study_registry(study_key)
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


def emit_cli_error(
    message: str,
    *,
    prefix: str | None = None,
    study_key: str | None = None,
    mask_phi: bool = True,
    sdk: Any = None,
    registry: SensitivityRegistry | None = None,
) -> str:
    """Redact *message*, emit it to ``stderr`` with optional *prefix*, and return redacted body."""
    redacted = format_cli_diagnostic_text(
        message,
        study_key=study_key,
        mask_phi=mask_phi,
        sdk=sdk,
        registry=registry,
    )
    rendered = f"{prefix}: {redacted}" if prefix else redacted
    print_error(rendered)
    return redacted


def emit_cli_validation_warnings(
    warnings: Sequence[Any],
    *,
    study_key: str | None = None,
    registry: SensitivityRegistry | None = None,
) -> list[str]:
    """Emit deduplicated, PHI-sanitized validation warnings to ``stderr``."""
    if not warnings:
        return []
    reg = registry if registry is not None else resolve_cli_study_registry(study_key)
    seen: set[tuple[str | None, str]] = set()
    emitted: list[str] = []
    for warn in warnings:
        rule_id = getattr(warn, "rule_id", None)
        raw_msg = getattr(warn, "message", str(warn))
        safe_msg = format_cli_diagnostic_text(str(raw_msg), study_key=study_key, registry=reg)
        key = (rule_id, safe_msg)
        if key in seen:
            continue
        seen.add(key)
        prefix = f"Warning [{rule_id}]: " if rule_id else "Warning: "
        line = f"{prefix}{safe_msg}"
        print_error(line)
        emitted.append(line)
    return emitted


def emit_cli_record_errors(
    record_errors: Sequence[Any],
    *,
    study_key: str | None = None,
    max_lines: int = MAX_DISPLAYED_RECORD_ERRORS,
    registry: SensitivityRegistry | None = None,
) -> list[str]:
    """Emit bounded, PHI-sanitized per-record error lines to ``stderr``."""
    lines = format_bounded_record_error_lines(
        record_errors,
        study_key=study_key,
        max_lines=max_lines,
        registry=registry,
    )
    for line in lines:
        print_error(line)
    return lines


__all__ = [
    "MAX_DISPLAYED_RECORD_ERRORS",
    "emit_cli_error",
    "emit_cli_record_errors",
    "emit_cli_validation_warnings",
    "format_bounded_record_error_lines",
    "format_cli_diagnostic_text",
    "resolve_cli_study_registry",
]
