"""CLI entry point for the iMednet TUI plugin."""

from __future__ import annotations

import argparse
import getpass
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from imednet.errors import ConfigurationError
from imednet.spi.cli import (
    PROFILE_ENV,
    ProfileSpec,
    SessionStateStore,
    VaultLockedError,
    VaultUnlockSession,
    add_mask_phi_arg,
    add_no_interactive,
    add_simulation_arg,
    add_study_key_args,
    build_profile_sdk,
    default_vault_path,
    inspect_credential_store,
    is_non_interactive,
    load_profile_registry,
    print_error,
    read_vault_kdf,
    redact_cli_secrets,
    simulation_mode_context,
    supports_interactive_stdin,
    validate_cli_path_segment,
    with_sdk,
)
from imednet.spi.facade import ImednetFacade
from imednet.spi.utils import get_study_context, resolve_profile_aware_study_key

from .terminal import is_interactive_terminal

_BATCH_SPLIT_RE = re.compile(r"[\s,]+")


def _parse_batch_args(raw_batches: Sequence[str] | str | None) -> list[str]:
    """Normalize repeatable or comma-separated CLI batch ID values."""
    if raw_batches is None:
        return []
    values = [raw_batches] if isinstance(raw_batches, str) else list(raw_batches)
    parsed: list[str] = []
    seen: set[str] = set()
    for entry in values:
        for token in _BATCH_SPLIT_RE.split(str(entry)):
            cleaned = token.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                parsed.append(cleaned)
    return parsed


def _has_ambient_profile_env_credentials(profile: ProfileSpec) -> bool:
    """Return True when shell environment variables already supply credentials for *profile*."""
    api_var = profile.api_key_env or "IMEDNET_API_KEY"
    sec_var = profile.security_key_env or "IMEDNET_SECURITY_KEY"
    oidc_var = profile.oidc_token_env or "IMEDNET_OIDC_TOKEN"
    has_oidc = bool((os.environ.get(oidc_var) or "").strip())
    has_api_pair = bool((os.environ.get(api_var) or "").strip()) and bool(
        (os.environ.get(sec_var) or "").strip()
    )
    return has_oidc or has_api_pair


def _unlock_vault_at_startup(
    vault_session: VaultUnlockSession,
    *,
    profile_name: str,
    vault_path: Path | None = None,
    kdf: str | None = None,
) -> None:
    """Prompt once with masked input to unlock an encrypted vault before starting Textual."""
    if not supports_interactive_stdin():
        raise ConfigurationError(
            "Encrypted credential vault is locked and requires an interactive TTY to unlock; "
            "set IMEDNET_VAULT_PASSPHRASE or IMEDNET_VAULT_KEY in non-interactive sessions."
        )
    target_path = vault_path if vault_path is not None else default_vault_path()
    effective_kdf = kdf if kdf is not None else (read_vault_kdf(target_path) or "pbkdf2-sha256")
    prompt = (
        f"Vault Fernet key for profile '{profile_name}': "
        if effective_kdf == "fernet"
        else f"Vault passphrase for profile '{profile_name}': "
    )
    try:
        secret = getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        raise ConfigurationError("Vault unlock cancelled.") from None
    if effective_kdf == "fernet":
        secret = secret.strip()
    if not secret:
        raise ConfigurationError("Vault unlock cancelled (empty input).")
    try:
        if effective_kdf == "fernet":
            vault_session.unlock_vault(target_path, key=secret)
        else:
            vault_session.unlock_vault(target_path, passphrase=secret)
    except ConfigurationError:
        raise
    except Exception:
        raise ConfigurationError(
            "Failed to unlock encrypted credential vault: invalid passphrase or key."
        ) from None


def _build_run_kwargs(
    args: argparse.Namespace | None,
    *,
    profile: ProfileSpec | None = None,
    available_profiles: Sequence[ProfileSpec] | None = None,
    resolved_study_override: str | None = None,
    resolved_batches_override: list[str] | None = None,
) -> dict[str, Any]:
    """Build keyword arguments for ``run_tui`` preserving exact legacy defaults."""
    force = bool(args and getattr(args, "force", False))
    raw_study = None
    raw_batches = None
    high_contrast = False
    mask_phi = True
    if args is not None:
        raw_study = getattr(args, "study_key", None) or getattr(args, "study", None)
        raw_batches = getattr(args, "batch_ids", None) or getattr(args, "batch", None)
        high_contrast = bool(getattr(args, "high_contrast", False))
        mask_phi = bool(getattr(args, "mask_phi", True))

    study_candidate = resolved_study_override if resolved_study_override is not None else raw_study
    study_key = (
        str(study_candidate).strip() if study_candidate and str(study_candidate).strip() else None
    )
    batch_ids = (
        list(resolved_batches_override)
        if resolved_batches_override is not None
        else _parse_batch_args(raw_batches)
    )

    run_kwargs: dict[str, Any] = {"force": force}
    if high_contrast:
        run_kwargs["high_contrast"] = True
    if study_key is not None:
        run_kwargs["study_key"] = study_key
    if batch_ids:
        run_kwargs["batch_ids"] = batch_ids
    if not mask_phi:
        run_kwargs["mask_phi"] = False
    if profile is not None:
        run_kwargs["profile"] = profile
        run_kwargs["profile_name"] = profile.name
    if available_profiles:
        run_kwargs["available_profiles"] = tuple(available_profiles)
    return run_kwargs


def setup_parser(subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register the 'tui' subparser."""
    tui_parser = subparsers.add_parser(
        "tui",
        help="Launch interactive terminal interface.",
        description="Interactive terminal interface for browsing clinical studies, sites, subjects, and jobs.",
    )
    add_study_key_args(tui_parser, flag_names=("-s", "--study", "--study-key"))
    tui_parser.add_argument(
        "-p",
        "--profile",
        dest="profile",
        metavar="NAME",
        default=argparse.SUPPRESS,
        help="Named profile from config.toml (manage with 'imednet profile add').",
    )
    tui_parser.add_argument(
        "-b",
        "--batch",
        "--batch-id",
        dest="batch_ids",
        action="append",
        default=None,
        help="Job batch ID to monitor in the Jobs tab (repeatable or comma-separated).",
    )
    tui_parser.add_argument(
        "--high-contrast",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable high-contrast mode for accessibility.",
    )
    tui_parser.add_argument(
        "--force",
        action="store_true",
        help="Force launch even if terminal streams appear non-interactive.",
    )
    add_no_interactive(tui_parser)
    add_simulation_arg(tui_parser)
    add_mask_phi_arg(tui_parser)

    @with_sdk
    def _launch(sdk: ImednetFacade, args: argparse.Namespace | None = None) -> None:
        from .app import run_tui

        run_kwargs = _build_run_kwargs(args)
        run_tui(sdk, **run_kwargs)

    def _launch_with_profile(
        profile: ProfileSpec,
        available_profiles: Sequence[ProfileSpec],
        args: argparse.Namespace | None,
        *,
        resolved_study: str | None,
        resolved_batches: list[str],
    ) -> None:
        from .app import run_tui

        sim_flag = bool(args and getattr(args, "simulation", False))
        sim_override: bool | None = True if sim_flag else None
        effective_sim = bool(sim_override) if sim_override is not None else bool(profile.simulation)
        vault_session = VaultUnlockSession()
        sdk: Any = None
        prompted_vault = False
        try:
            try:
                if (
                    not effective_sim
                    and not profile.env_file
                    and not _has_ambient_profile_env_credentials(profile)
                ):
                    store_status = inspect_credential_store(
                        profile=profile.name,
                        unlock_session=vault_session,
                    )
                    if store_status.state == "locked":
                        prompted_vault = True
                        _unlock_vault_at_startup(vault_session, profile_name=profile.name)
                try:
                    sdk = build_profile_sdk(
                        profile,
                        simulation_override=sim_override,
                        unlock_session=vault_session,
                    )
                except VaultLockedError as locked_exc:
                    if prompted_vault:
                        raise
                    prompted_vault = True
                    _unlock_vault_at_startup(
                        vault_session,
                        profile_name=profile.name,
                        vault_path=locked_exc.vault_path,
                        kdf=locked_exc.kdf,
                    )
                    sdk = build_profile_sdk(
                        profile,
                        simulation_override=sim_override,
                        unlock_session=vault_session,
                    )
            except ConfigurationError as exc:
                print_error(f"Configuration Error: {redact_cli_secrets(str(exc), sdk=sdk)}")
                raise SystemExit(1) from None
            except Exception as exc:
                print_error(f"Error initializing SDK: {redact_cli_secrets(str(exc), sdk=sdk)}")
                raise SystemExit(1) from None

            run_kwargs = _build_run_kwargs(
                args,
                profile=profile,
                available_profiles=available_profiles,
                resolved_study_override=resolved_study,
                resolved_batches_override=resolved_batches,
            )
            if vault_session.is_unlocked:
                run_kwargs["vault_session"] = vault_session
            run_tui(sdk, **run_kwargs)
        finally:
            vault_session.clear()
            close = getattr(sdk, "close", None)
            if callable(close):
                close()

    def _extract_explicit_tui_study(args: argparse.Namespace | None) -> str | None:
        if args is None:
            return None
        flag_val: str | None = getattr(args, "study_key_flag", None)
        pos_val: str | None = getattr(args, "study_key", None)
        flag_clean = (
            str(flag_val).strip() if flag_val is not None and str(flag_val).strip() else None
        )
        pos_clean = str(pos_val).strip() if pos_val is not None and str(pos_val).strip() else None
        if flag_clean is not None and pos_clean is not None:
            if flag_val != pos_val:
                tui_parser.error(
                    f"conflicting values provided for study_key: '{flag_val}' (flag) and '{pos_val}' (positional)"
                )
            return flag_clean
        if flag_clean is not None:
            return flag_clean
        if pos_clean is not None:
            return pos_clean
        legacy_study = getattr(args, "study", None)
        if legacy_study is not None and str(legacy_study).strip():
            return str(legacy_study).strip()
        return None

    def run_tui_command(args: argparse.Namespace | None = None) -> None:
        old_high_contrast = os.environ.get("IMEDNET_HIGH_CONTRAST")
        try:
            explicit_study = _extract_explicit_tui_study(args)

            no_interactive = bool(args and getattr(args, "no_interactive", False))
            if no_interactive or is_non_interactive():
                print_error(
                    "Error: Interactive terminal required; cannot run the TUI in non-interactive mode."
                )
                raise SystemExit(1)

            force = bool(args and getattr(args, "force", False))
            if not force and not is_interactive_terminal():
                print_error("Error: Interactive terminal required to run the TUI interface.")
                raise SystemExit(1)

            raw_profile = getattr(args, "profile", None) if args is not None else None
            requested_profile = (
                str(raw_profile).strip()
                if raw_profile and str(raw_profile).strip()
                else (os.environ.get(PROFILE_ENV, "").strip() or None)
            )

            try:
                registry = load_profile_registry()
            except ConfigurationError as exc:
                print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
                raise SystemExit(1) from None

            selected_profile: ProfileSpec | None = None
            if requested_profile is not None:
                selected_profile = registry.get(requested_profile)
                if selected_profile is None:
                    print_error(
                        f"Error: Profile '{requested_profile}' not found in '{registry.source_path}'."
                    )
                    raise SystemExit(1)
            elif registry.default_profile is not None:
                selected_profile = registry.get(registry.default_profile)

            resolved_study = (
                explicit_study
                or get_study_context()
                or (os.environ.get("IMEDNET_STUDY_KEY") or "").strip()
                or None
            )
            if resolved_study is None:
                session_store = SessionStateStore()
                if selected_profile is not None:
                    is_config_toml_profile = (
                        getattr(selected_profile, "config_source_path", None) is not None
                    )
                    resolved_study = resolve_profile_aware_study_key(
                        profile=selected_profile.name,
                        include_registry=is_config_toml_profile,
                        session_lookup=lambda active_profile: session_store.resolve_study_key(
                            active_profile,
                            allow_active_fallback=False,
                        ),
                    )
                    if resolved_study is None and not is_config_toml_profile:
                        resolved_study = selected_profile.default_study
                else:
                    resolved_study = resolve_profile_aware_study_key(
                        profile=None,
                        session_lookup=lambda active_profile: session_store.resolve_study_key(
                            active_profile,
                            allow_active_fallback=active_profile is None,
                        ),
                    )
            if resolved_study is not None and args is not None:
                args.study_key = resolved_study

            raw_batches = (
                (getattr(args, "batch_ids", None) or getattr(args, "batch", None))
                if args is not None
                else None
            )
            parsed_batches = _parse_batch_args(raw_batches)
            if not parsed_batches and selected_profile is not None and resolved_study is not None:
                parsed_batches = (
                    SessionStateStore()
                    .load()
                    .batches_for(
                        selected_profile.name,
                        resolved_study,
                    )
                )

            if args is not None:
                if resolved_study is not None:
                    validate_cli_path_segment(resolved_study, name="study_key")
                for batch_id in parsed_batches:
                    validate_cli_path_segment(batch_id, name="batch_id")

            if selected_profile is not None:
                _launch_with_profile(
                    selected_profile,
                    tuple(registry.profiles.values()),
                    args,
                    resolved_study=resolved_study,
                    resolved_batches=parsed_batches,
                )
            else:
                with simulation_mode_context(bool(args and getattr(args, "simulation", False))):
                    _launch(args)
        finally:
            if old_high_contrast is not None:
                os.environ["IMEDNET_HIGH_CONTRAST"] = old_high_contrast
            else:
                os.environ.pop("IMEDNET_HIGH_CONTRAST", None)

    tui_parser.set_defaults(func=run_tui_command)
