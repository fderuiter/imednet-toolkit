"""Shared CLI PROD confirmation guardrail for live batch writes and profile switches."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from imednet.constants import DEFAULT_BASE_URL
from imednet.profiles import EnvironmentTier, ProfileConfig, resolve_active_profile_scope
from imednet.utils.validators import parse_bool

from ..decorators import redact_cli_secrets
from .args import resolve_output_format
from .output import print_error
from .profiles import infer_environment_tier
from .terminal import (
    SIMULATION_MODE_ENV,
    is_json_output_mode,
    is_non_interactive,
    supports_interactive_stdin,
)

if TYPE_CHECKING:
    from imednet.sdk import ImednetSDK

_CONFIRM_PROD_ANSWERS: frozenset[str] = frozenset({"y", "yes"})


def add_confirm_prod_arg(parser: argparse.ArgumentParser) -> None:
    """Register the explicit ``--confirm-prod`` override flag on *parser*."""
    parser.add_argument(
        "--confirm-prod",
        dest="confirm_prod",
        action="store_true",
        default=False,
        help="Skip interactive confirmation when targeting a PROD environment.",
    )


def _clean_optional_str(value: Any) -> str | None:
    """Return a stripped non-empty string, ignoring non-string values such as mocks."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def sanitize_endpoint_display(base_url: str | None) -> str:
    """Return a credential-free, secret-redacted endpoint string for guardrail messages."""
    candidate = _clean_optional_str(base_url) or DEFAULT_BASE_URL
    parsed = urlparse(candidate if "://" in candidate else f"https://{candidate}")
    if parsed.hostname:
        scheme = parsed.scheme or "https"
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        path = parsed.path.rstrip("/")
        display = f"{scheme}://{host}{port}{path}"
    else:
        display = candidate.split("?", 1)[0].split("#", 1)[0]
    return redact_cli_secrets(display)


def resolve_cli_write_environment(
    sdk: ImednetSDK,
    args: argparse.Namespace,
) -> tuple[EnvironmentTier, str | None, str]:
    """Resolve ``(tier, profile_name, display_endpoint)`` for a CLI batch write."""
    sdk_client = getattr(sdk, "client", None)
    sdk_config = getattr(sdk, "config", None) or getattr(sdk_client, "config", None)

    explicit_profile = _clean_optional_str(getattr(args, "profile", None)) or _clean_optional_str(
        getattr(sdk_config, "profile", None)
    )
    active_profile, registry = resolve_active_profile_scope(
        profile=explicit_profile,
        load_registry=True,
    )
    profile_spec: ProfileConfig | None = (
        registry.get(active_profile)
        if active_profile is not None and registry is not None
        else None
    )

    is_simulation = (
        getattr(args, "simulation", None) is True
        or parse_bool(os.environ.get(SIMULATION_MODE_ENV, "false"), strict=False)
        or getattr(sdk_config, "simulation_mode", None) is True
        or getattr(sdk_client, "simulation_mode", None) is True
        or (profile_spec is not None and profile_spec.simulation_mode is True)
    )

    base_url = (
        _clean_optional_str(getattr(sdk_config, "base_url", None))
        or _clean_optional_str(getattr(sdk_client, "base_url", None))
        or _clean_optional_str(getattr(sdk, "_base_url", None))
        or (_clean_optional_str(profile_spec.base_url) if profile_spec is not None else None)
        or _clean_optional_str(os.environ.get("IMEDNET_BASE_URL"))
        or DEFAULT_BASE_URL
    )
    explicit_env = profile_spec.environment if profile_spec is not None else None
    tier = infer_environment_tier(
        base_url,
        simulation=is_simulation,
        explicit=explicit_env,
    )
    return tier, active_profile, sanitize_endpoint_display(base_url)


def _format_target_summary(
    *,
    profile_name: str | None,
    endpoint: str,
    study_key: str | None = None,
) -> str:
    """Format a safe, non-PHI, secret-redacted target summary for PROD warnings."""
    safe_profile = _clean_optional_str(profile_name)
    parts: list[str] = [
        f"profile='{redact_cli_secrets(safe_profile)}'" if safe_profile else "profile=<unprofiled>",
        f"endpoint='{sanitize_endpoint_display(endpoint)}'",
    ]
    safe_study = _clean_optional_str(study_key)
    if safe_study:
        parts.append(f"study_key='{redact_cli_secrets(safe_study)}'")
    return ", ".join(parts)


@dataclass(frozen=True)
class ProdConfirmationRequest:
    """Parameters describing a CLI operation subject to the ``PROD`` confirmation guardrail."""

    tier: EnvironmentTier
    action_description: str
    endpoint: str
    profile_name: str | None = None
    study_key: str | None = None
    confirm_prod: bool = False
    dry_run: bool = False
    no_interactive: bool = False
    output_format: str | None = None
    uses_stdin_payload: bool = False


def require_prod_confirmation(request: ProdConfirmationRequest) -> bool:
    """Enforce the CLI ``PROD`` confirmation guardrail.

    Returns ``True`` when the target tier is ``PROD`` and execution is authorized
    (via interactive confirmation or ``--confirm-prod``), or ``False`` when bypassed
    for ``dry_run`` or non-``PROD`` tiers. Exits non-zero on ``stderr`` if aborted.
    """
    if request.dry_run or request.tier != "PROD":
        return False
    if request.confirm_prod:
        return True

    target_desc = _format_target_summary(
        profile_name=request.profile_name,
        endpoint=request.endpoint,
        study_key=request.study_key,
    )

    resolved_format = resolve_output_format(request.output_format)
    cannot_prompt = (
        request.no_interactive
        or is_non_interactive()
        or resolved_format == "json"
        or is_json_output_mode()
        or request.uses_stdin_payload
        or not supports_interactive_stdin()
    )
    if cannot_prompt:
        print_error(
            f"Error: Refusing {request.action_description} against PROD ({target_desc}) without "
            "confirmation in non-interactive mode. Pass --confirm-prod to proceed."
        )
        sys.exit(1)

    print_error(f"WARNING: About to run {request.action_description} against PROD ({target_desc}).")
    try:
        sys.stderr.write("Continue against PROD? [y/N]: ")
        sys.stderr.flush()
        response = sys.stdin.readline()
    except KeyboardInterrupt:
        print_error("\nAborted by user.")
        sys.exit(130)

    if response.strip().lower() not in _CONFIRM_PROD_ANSWERS:
        print_error("Aborted: PROD confirmation declined.")
        sys.exit(1)

    return True
