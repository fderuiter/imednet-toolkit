"""Opt-in named profile resolution and atomic user-local session state for CLI and TUI."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
import tomllib
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from imednet._profile_resolution import (
    ProfileResolutionOptions,
    ProfileResolutionSpec,
    filter_credentials_for_auth_mode,
    load_cwd_dotenv,
    load_profile_env_file,
    normalize_auth_mode,
    resolve_profile_auth,
    resolve_profile_oidc_verification,
)
from imednet.auth.credentials import CredentialSource
from imednet.config import Config, OIDCVerificationConfig, merge_config_overrides
from imednet.constants import DEFAULT_BASE_URL
from imednet.errors.hints import resolve_config_recovery_hint
from imednet.errors.validation import ConfigurationError
from imednet.profiles import (
    EnvironmentTier,
    ProfileConfig,
    _clean_optional_float,
    _ensure_private_parent_dir,
    _matches_any_directory,
    default_config_path,
    load_config_registry,
    normalize_environment_tier,
)
from imednet.utils.url import validate_path_segment
from imednet.utils.validators import parse_bool

if TYPE_CHECKING:
    from imednet.auth.stores import VaultUnlockSession
    from imednet.sdk import ImednetSDK

__all__ = [
    "AUTH_MODE_API_KEY",
    "AUTH_MODE_OIDC",
    "AUTH_MODE_SIM",
    "DEFAULT_PROFILE_NAME",
    "PROFILES_FILE_ENV",
    "PROFILE_ENV",
    "SESSION_FILE_ENV",
    "AuthMode",
    "EnvironmentTier",
    "ProfileRegistry",
    "ProfileSpec",
    "SessionState",
    "SessionStateStore",
    "build_profile_sdk",
    "default_profiles_path",
    "default_session_path",
    "infer_auth_mode",
    "infer_environment_tier",
    "load_profile_registry",
    "load_session_state",
    "resolve_profile_config",
]

AuthMode = Literal["OIDC", "API Key", "Sim"]

AUTH_MODE_OIDC: AuthMode = "OIDC"
AUTH_MODE_API_KEY: AuthMode = "API Key"
AUTH_MODE_SIM: AuthMode = "Sim"

DEFAULT_PROFILE_NAME = "default"
PROFILE_ENV = "IMEDNET_PROFILE"
PROFILES_FILE_ENV = "IMEDNET_PROFILES_FILE"
SESSION_FILE_ENV = "IMEDNET_SESSION_FILE"

_FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "security_key",
        "securitykey",
        "oidc_token",
        "oidctoken",
        "oidc_public_key",
        "oidcpublickey",
        "token",
        "password",
        "secret",
        "client_secret",
    }
)


def default_profiles_path() -> Path:
    """Return the user-local path for opt-in named profile metadata."""
    override = os.environ.get(PROFILES_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "imednet" / "profiles.toml"
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "imednet" / "profiles.toml"


def default_session_path() -> Path:
    """Return the user-local path for persisted CLI/TUI session state."""
    override = os.environ.get(SESSION_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "imednet" / "session.json"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state"
    return base / "imednet" / "session.json"


def _is_default_session_dir(parent: Path) -> bool:
    """Return True when *parent* matches a dedicated default ``imednet`` session directory."""
    candidates: list[Path] = []
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        with contextlib.suppress(OSError, RuntimeError):
            candidates.append(Path(xdg_state).expanduser() / "imednet")
    with contextlib.suppress(OSError, RuntimeError):
        candidates.append(Path.home() / ".local" / "state" / "imednet")
    return _matches_any_directory(parent, candidates)


def infer_environment_tier(
    base_url: str | None = None,
    *,
    simulation: bool = False,
    explicit: str | None = None,
) -> EnvironmentTier:
    """Classify an endpoint into ``PROD``, ``UAT``, ``STAGING``, or ``SIM``."""
    if simulation:
        return "SIM"
    normalized = normalize_environment_tier(explicit)
    if normalized is not None:
        return normalized

    candidate = (base_url or DEFAULT_BASE_URL).strip().lower()
    parsed = urlparse(candidate if "://" in candidate else f"https://{candidate}")
    host_and_path = f"{parsed.hostname or ''}{parsed.path}".lower()
    if "uat" in host_and_path:
        return "UAT"
    if any(
        marker in host_and_path
        for marker in ("staging", "stage", "sandbox", ".qa.", "-qa", "qa.", "dev.", "-dev", "test")
    ):
        return "STAGING"
    return "PROD"


def infer_auth_mode(
    *,
    simulation: bool = False,
    oidc_token: str | None = None,
    api_key: str | None = None,
    security_key: str | None = None,
    explicit: str | None = None,
) -> AuthMode:
    """Resolve the display authentication mode (``OIDC``, ``API Key``, or ``Sim``)."""
    if simulation:
        return AUTH_MODE_SIM
    normalized = normalize_auth_mode(explicit)
    if normalized == "sim":
        return AUTH_MODE_SIM
    if normalized == "oidc":
        return AUTH_MODE_OIDC
    if normalized == "api_key":
        return AUTH_MODE_API_KEY
    if oidc_token and oidc_token.strip():
        return AUTH_MODE_OIDC
    if (api_key and api_key.strip()) or (security_key and security_key.strip()):
        return AUTH_MODE_API_KEY
    return AUTH_MODE_API_KEY


@dataclass(frozen=True)
class ProfileSpec:
    """Named profile metadata; never stores plaintext credentials."""

    name: str
    base_url: str | None = None
    environment: EnvironmentTier | None = None
    auth_mode: AuthMode | None = None
    default_study: str | None = None
    simulation: bool = False
    env_file: str | None = None
    api_key_env: str | None = None
    security_key_env: str | None = None
    oidc_token_env: str | None = None
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_algorithms: tuple[str, ...] | None = None
    oidc_public_key_env: str | None = None
    config_source_path: Path | None = None
    oidc_leeway: float | None = None
    _from_profiles_file: bool = field(default=False, init=False, repr=False, compare=False)

    @property
    def is_explicit_profile(self) -> bool:
        """Return whether this profile was loaded from ``config.toml`` or ``profiles.toml``."""
        return self.config_source_path is not None or self._from_profiles_file

    @property
    def resolved_tier(self) -> EnvironmentTier:
        """Return the effective environment tier for this profile."""
        return infer_environment_tier(
            self.base_url,
            simulation=self.simulation,
            explicit=self.environment,
        )

    @property
    def resolved_auth_mode(self) -> AuthMode:
        """Return the effective authentication mode label for this profile."""
        if self.simulation:
            return AUTH_MODE_SIM
        if self.auth_mode is not None:
            return self.auth_mode
        if self.oidc_token_env:
            return AUTH_MODE_OIDC
        return AUTH_MODE_API_KEY

    @property
    def secret_env_vars(self) -> tuple[str, ...]:
        """Return configured custom secret environment variable names for redaction."""
        return tuple(
            cleaned
            for var_name in (
                self.api_key_env,
                self.security_key_env,
                self.oidc_token_env,
                self.oidc_public_key_env,
            )
            if isinstance(var_name, str) and (cleaned := var_name.strip())
        )


@dataclass(frozen=True)
class ProfileRegistry:
    """Loaded collection of named profiles from an opt-in config file."""

    profiles: dict[str, ProfileSpec] = field(default_factory=dict)
    default_profile: str | None = None
    source_path: Path | None = None

    def get(self, name: str) -> ProfileSpec | None:
        """Return the ``ProfileSpec`` matching *name*, or ``None`` if absent."""
        return self.profiles.get(name.strip())

    def names(self) -> tuple[str, ...]:
        """Return configured profile names in deterministic order."""
        return tuple(self.profiles.keys())


def _optional_str(mapping: Mapping[str, Any], key: str, *, profile_name: str) -> str | None:
    raw = mapping.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigurationError(f"Profile {profile_name!r} field {key!r} must be a string")
    cleaned = raw.strip()
    return cleaned or None


def _optional_algorithms(
    mapping: Mapping[str, Any],
    key: str,
    *,
    profile_name: str,
) -> tuple[str, ...] | None:
    raw = mapping.get(key)
    if raw is None:
        return None
    if isinstance(raw, str):
        parsed = tuple(item.strip() for item in raw.split(",") if item.strip())
        return parsed or None
    if isinstance(raw, (list, tuple)) and all(isinstance(item, str) for item in raw):
        parsed = tuple(item.strip() for item in raw if item.strip())
        return parsed or None
    raise ConfigurationError(
        f"Profile {profile_name!r} field {key!r} must be a string or list of strings"
    )


def _parse_profile_entry(name: str, entry: Any) -> ProfileSpec:
    if not isinstance(entry, Mapping):
        raise ConfigurationError(f"Profile {name!r} must be a TOML table")
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ConfigurationError("Profile name must not be empty")

    for raw_key in entry:
        normalized_key = str(raw_key).strip().lower()
        if normalized_key in _FORBIDDEN_SECRET_KEYS:
            raise ConfigurationError(
                f"Profile {cleaned_name!r} must not store plaintext secret {raw_key!r}; "
                "use '*_env' variable references, 'env_file', or a CredentialSource instead."
            )

    raw_sim = entry.get("simulation", False)
    if isinstance(raw_sim, bool):
        simulation = raw_sim
    elif isinstance(raw_sim, str):
        simulation = parse_bool(raw_sim, strict=True)
    else:
        raise ConfigurationError(f"Profile {cleaned_name!r} field 'simulation' must be a boolean")

    base_url = _optional_str(entry, "base_url", profile_name=cleaned_name)
    raw_env = _optional_str(entry, "environment", profile_name=cleaned_name) or _optional_str(
        entry, "tier", profile_name=cleaned_name
    )
    environment = (
        infer_environment_tier(base_url, simulation=simulation, explicit=raw_env)
        if raw_env is not None or simulation
        else infer_environment_tier(base_url, simulation=False)
    )

    raw_auth = _optional_str(entry, "auth_mode", profile_name=cleaned_name)
    auth_mode: AuthMode | None = (
        infer_auth_mode(simulation=simulation, explicit=raw_auth)
        if raw_auth is not None
        else (AUTH_MODE_SIM if simulation else None)
    )

    default_study = _optional_str(entry, "default_study", profile_name=cleaned_name)
    if default_study is not None:
        validate_path_segment(default_study, name="default_study")

    spec = ProfileSpec(
        name=cleaned_name,
        base_url=base_url,
        environment=environment,
        auth_mode=auth_mode,
        default_study=default_study,
        simulation=simulation,
        env_file=_optional_str(entry, "env_file", profile_name=cleaned_name),
        api_key_env=_optional_str(entry, "api_key_env", profile_name=cleaned_name),
        security_key_env=_optional_str(entry, "security_key_env", profile_name=cleaned_name),
        oidc_token_env=_optional_str(entry, "oidc_token_env", profile_name=cleaned_name),
        oidc_issuer=_optional_str(entry, "oidc_issuer", profile_name=cleaned_name),
        oidc_audience=_optional_str(entry, "oidc_audience", profile_name=cleaned_name),
        oidc_jwks_url=_optional_str(entry, "oidc_jwks_url", profile_name=cleaned_name),
        oidc_algorithms=_optional_algorithms(entry, "oidc_algorithms", profile_name=cleaned_name),
        oidc_public_key_env=_optional_str(entry, "oidc_public_key_env", profile_name=cleaned_name),
        oidc_leeway=_clean_optional_float(
            entry,
            "oidc_leeway",
            context=f"Profile {cleaned_name!r}",
            allow_zero=True,
        ),
    )
    object.__setattr__(spec, "_from_profiles_file", True)
    return spec


def _adapt_profile_config(
    cfg: ProfileConfig,
    *,
    config_path: Path | None,
) -> ProfileSpec:
    """Adapt a canonical ``config.toml`` :class:`ProfileConfig` into a :class:`ProfileSpec`."""
    simulation = bool(cfg.simulation_mode)
    environment = infer_environment_tier(
        cfg.base_url,
        simulation=simulation,
        explicit=cfg.environment,
    )
    auth_mode: AuthMode | None
    if simulation:
        auth_mode = AUTH_MODE_SIM
    elif cfg.auth_mode is not None:
        auth_mode = infer_auth_mode(simulation=False, explicit=cfg.auth_mode)
    elif cfg.oidc_token:
        auth_mode = AUTH_MODE_OIDC
    elif cfg.api_key or cfg.security_key:
        auth_mode = AUTH_MODE_API_KEY
    else:
        auth_mode = None

    return ProfileSpec(
        name=cfg.name,
        base_url=cfg.base_url,
        environment=environment,
        auth_mode=auth_mode,
        default_study=cfg.study_key,
        simulation=simulation,
        env_file=cfg.env_file,
        api_key_env=cfg.api_key_env,
        security_key_env=cfg.security_key_env,
        oidc_token_env=cfg.oidc_token_env,
        oidc_issuer=cfg.oidc_issuer,
        oidc_audience=cfg.oidc_audience,
        oidc_jwks_url=cfg.oidc_jwks_url,
        oidc_algorithms=cfg.oidc_algorithms,
        oidc_public_key_env=cfg.oidc_public_key_env,
        config_source_path=config_path,
        oidc_leeway=cfg.oidc_leeway,
    )


def _load_legacy_profiles_file(target: Path) -> ProfileRegistry:
    """Load legacy ``profiles.toml`` metadata with strict plaintext secret rejection."""
    if not target.exists():
        return ProfileRegistry(profiles={}, default_profile=None, source_path=target)

    try:
        raw_bytes = target.read_bytes()
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(
            f"Failed to read profiles config at '{target}': {type(exc).__name__}"
        ) from None

    raw_profiles = parsed.get("profiles", {})
    if not isinstance(raw_profiles, Mapping):
        raise ConfigurationError("Profiles config '[profiles]' section must be a table")

    profiles: dict[str, ProfileSpec] = {}
    custom_secret_env_vars: list[str] = []
    for prof_name, prof_entry in raw_profiles.items():
        spec = _parse_profile_entry(str(prof_name), prof_entry)
        profiles[spec.name] = spec
        custom_secret_env_vars.extend(spec.secret_env_vars)

    if custom_secret_env_vars:
        from imednet.cli._redaction import register_cli_secret_env_vars

        register_cli_secret_env_vars(*custom_secret_env_vars)

    raw_default = parsed.get("default_profile")
    default_profile: str | None = None
    if raw_default is not None:
        if not isinstance(raw_default, str) or not raw_default.strip():
            raise ConfigurationError("Profiles config 'default_profile' must be a non-empty string")
        default_profile = raw_default.strip()
        if default_profile not in profiles:
            raise ConfigurationError(
                f"Default profile {default_profile!r} is not defined in '{target}'"
            )

    return ProfileRegistry(
        profiles=profiles,
        default_profile=default_profile,
        source_path=target,
    )


def _emit_legacy_profiles_deprecation(legacy_path: Path, config_path: Path) -> None:
    """Warn users that ``profiles.toml`` / ``IMEDNET_PROFILES_FILE`` is deprecated."""
    message = (
        f"Legacy profiles file '{legacy_path}' (and {PROFILES_FILE_ENV}) is deprecated; "
        f"migrate profiles to '{config_path}' using 'imednet profile add'."
    )
    warnings.warn(message, DeprecationWarning, stacklevel=3)
    from imednet.cli.utils.output import print_error

    print_error(f"Warning: {message}")


def load_profile_registry(
    path: Path | None = None,
    *,
    emit_deprecation_warning: bool = True,
) -> ProfileRegistry:
    """Load named profiles from canonical ``config.toml`` with legacy ``profiles.toml`` fallback.

    When *path* is explicitly provided, reads that legacy ``profiles.toml`` file directly with
    strict plaintext secret rejection. When *path* is ``None``, loads ``config.toml`` first and
    falls back to ``profiles.toml`` (or ``IMEDNET_PROFILES_FILE``) when present, emitting a
    deprecation notice.
    """
    if path is not None:
        return _load_legacy_profiles_file(path)

    config_path = default_config_path()
    config_registry = load_config_registry(config_path)

    profiles: dict[str, ProfileSpec] = {}
    custom_secret_env_vars: list[str] = []
    for name in config_registry.names():
        spec = _adapt_profile_config(config_registry.profiles[name], config_path=config_path)
        profiles[spec.name] = spec
        custom_secret_env_vars.extend(spec.secret_env_vars)

    legacy_path = default_profiles_path()
    legacy_registry: ProfileRegistry | None = None
    if legacy_path.exists():
        legacy_registry = _load_legacy_profiles_file(legacy_path)
        for name, spec in legacy_registry.profiles.items():
            if name not in profiles:
                profiles[name] = spec
                custom_secret_env_vars.extend(spec.secret_env_vars)
        if emit_deprecation_warning:
            _emit_legacy_profiles_deprecation(legacy_path, config_path)

    if custom_secret_env_vars:
        from imednet.cli._redaction import register_cli_secret_env_vars

        register_cli_secret_env_vars(*custom_secret_env_vars)

    default_profile = config_registry.active_profile
    if default_profile is None and legacy_registry is not None:
        default_profile = legacy_registry.default_profile

    source_path = config_path if config_path.exists() or not legacy_path.exists() else legacy_path

    return ProfileRegistry(
        profiles=profiles,
        default_profile=default_profile,
        source_path=source_path,
    )


def _read_dotenv_file(env_file: Path | None) -> dict[str, str]:
    """Read key/value pairs from a ``.env`` file without mutating ``os.environ``."""
    if env_file is not None:
        return load_profile_env_file(env_file, profile_name=str(env_file))
    return load_cwd_dotenv()


def _build_resolution_spec(
    profile: ProfileSpec,
    *,
    config_profile: ProfileConfig | None,
) -> ProfileResolutionSpec:
    """Adapt a TUI :class:`ProfileSpec` and optional :class:`ProfileConfig` to the core resolver."""
    return ProfileResolutionSpec(
        name=profile.name,
        base_url=profile.base_url,
        api_key=config_profile.api_key if config_profile is not None else None,
        security_key=config_profile.security_key if config_profile is not None else None,
        oidc_token=config_profile.oidc_token if config_profile is not None else None,
        simulation_mode=(
            True
            if profile.simulation
            else (config_profile.simulation_mode if config_profile is not None else None)
        ),
        auth_mode=profile.auth_mode,
        env_file=profile.env_file,
        api_key_env=profile.api_key_env,
        security_key_env=profile.security_key_env,
        oidc_token_env=profile.oidc_token_env,
        oidc_issuer=profile.oidc_issuer,
        oidc_audience=profile.oidc_audience,
        oidc_jwks_url=profile.oidc_jwks_url,
        oidc_algorithms=profile.oidc_algorithms,
        oidc_public_key_env=profile.oidc_public_key_env,
        oidc_leeway=profile.oidc_leeway,
    )


def _resolve_oidc_verification(
    profile: ProfileSpec,
    *,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
) -> OIDCVerificationConfig | None:
    """Resolve optional OIDC verification metadata for *profile*."""
    return resolve_profile_oidc_verification(
        _build_resolution_spec(profile, config_profile=None),
        env_file_values=env_file_values,
        fallback_dotenv=fallback_dotenv,
        auth_mode=normalize_auth_mode(profile.auth_mode),
        simulation_mode=profile.simulation,
    )


def _filter_credentials_for_auth_mode(
    api_key: str | None,
    security_key: str | None,
    oidc_token: str | None,
    *,
    auth_mode: AuthMode | None,
) -> tuple[str | None, str | None, str | None]:
    """Normalize credential strings and drop fields incompatible with *auth_mode*."""
    return filter_credentials_for_auth_mode(
        api_key,
        security_key,
        oidc_token,
        auth_mode=normalize_auth_mode(auth_mode),
    )


def _resolve_persistent_store_profile(
    profile: ProfileSpec,
    *,
    config_profile: ProfileConfig | None,
) -> str | None:
    """Return the CredentialStore profile scope for *profile*.

    Named profiles always scope strictly to ``profile.name`` (never falling back
    to the unscoped ``default`` slot). Only the synthetic unscoped ``default``
    profile without a ``config.toml`` or ``profiles.toml`` entry maps to ``None``.
    """
    if (
        profile.name == DEFAULT_PROFILE_NAME
        and config_profile is None
        and not profile.is_explicit_profile
    ):
        return None
    return profile.name


def resolve_profile_config(
    profile: ProfileSpec,
    *,
    credential_source: CredentialSource | None = None,
    simulation_override: bool | None = None,
    unlock_session: VaultUnlockSession | None = None,
) -> Config:
    """Resolve a fresh :class:`Config` for *profile* without persisting secrets.

    Uses the shared core profile resolver with ``env_precedence="env_file_first"`` so
    TUI profile switching isolates a profile's ``env_file`` and custom ``*_env``
    variables from ambient shell ``IMEDNET_*`` keys.
    """
    from imednet.cli._redaction import register_cli_secret_env_vars, set_active_profile_secrets
    from imednet.config import _read_credential_source, _resolve_persistent_store

    register_cli_secret_env_vars(*profile.secret_env_vars)

    config_profile: ProfileConfig | None = None
    if profile.config_source_path is not None:
        config_profile = load_config_registry(profile.config_source_path).get(profile.name)

    store_profile = _resolve_persistent_store_profile(profile, config_profile=config_profile)
    spec = _build_resolution_spec(profile, config_profile=config_profile)

    effective_sim = (
        bool(simulation_override)
        if simulation_override is not None
        else (profile.simulation or normalize_auth_mode(profile.auth_mode) == "sim")
    )
    fallback_dotenv: dict[str, str] = (
        load_cwd_dotenv()
        if (not effective_sim and not profile.env_file and store_profile is None)
        else {}
    )

    resolved = resolve_profile_auth(
        spec,
        ProfileResolutionOptions(
            explicit_simulation_mode=simulation_override,
            credential_source=credential_source,
            read_credential_source=_read_credential_source,
            persistent_store_loader=(
                (
                    lambda: _resolve_persistent_store(
                        profile=store_profile,
                        unlock_session=unlock_session,
                    )
                )
                if unlock_session is not None
                else (lambda: _resolve_persistent_store(profile=store_profile))
            ),
            fallback_dotenv=fallback_dotenv,
            allow_cwd_dotenv=(store_profile is None),
            env_precedence="env_file_first",
        ),
    )

    if resolved.effective_simulation:
        sim_config = merge_config_overrides(
            Config(),
            base_url=profile.base_url,
            timeout=config_profile.timeout if config_profile is not None else None,
            strict_mode=config_profile.strict_mode if config_profile is not None else None,
            simulation_mode=True,
            result_resolution_policy=(
                config_profile.result_resolution_policy if config_profile is not None else None
            ),
            profile=profile.name,
            default_study_key=profile.default_study,
            credential_source=credential_source,
        )
        set_active_profile_secrets(
            sim_config.api_key,
            sim_config.security_key,
            sim_config.oidc_token,
            config_profile.api_key if config_profile is not None else None,
            config_profile.security_key if config_profile is not None else None,
            config_profile.oidc_token if config_profile is not None else None,
        )
        return sim_config

    set_active_profile_secrets(
        resolved.api_key,
        resolved.security_key,
        resolved.oidc_token,
        config_profile.api_key if config_profile is not None else None,
        config_profile.security_key if config_profile is not None else None,
        config_profile.oidc_token if config_profile is not None else None,
        resolved.oidc_verification.public_key
        if resolved.oidc_verification is not None
        and isinstance(resolved.oidc_verification.public_key, str)
        else None,
    )

    if resolved.normalized_auth_mode == "oidc" and not (
        resolved.oidc_token and resolved.oidc_token.strip()
    ):
        raise ConfigurationError(
            f"OIDC token is required for profile {profile.name!r} (auth_mode='oidc')",
            hint=resolve_config_recovery_hint("both"),
        )

    return merge_config_overrides(
        Config(),
        api_key=resolved.api_key,
        security_key=resolved.security_key,
        base_url=resolved.base_url,
        oidc_token=resolved.oidc_token,
        timeout=config_profile.timeout if config_profile is not None else None,
        strict_mode=config_profile.strict_mode if config_profile is not None else None,
        oidc_verification=resolved.oidc_verification,
        result_resolution_policy=(
            config_profile.result_resolution_policy if config_profile is not None else None
        ),
        profile=profile.name,
        default_study_key=profile.default_study,
        simulation_mode=False,
    )


def build_profile_sdk(
    profile: ProfileSpec,
    *,
    credential_source: CredentialSource | None = None,
    simulation_override: bool | None = None,
    unlock_session: VaultUnlockSession | None = None,
) -> ImednetSDK:
    """Construct a fresh :class:`ImednetSDK` bound to *profile* and fresh credentials."""
    from imednet.cli._redaction import _extract_config_secrets, cli_secret_context
    from imednet.sdk import ImednetSDK

    config = resolve_profile_config(
        profile,
        credential_source=credential_source,
        simulation_override=simulation_override,
        unlock_session=unlock_session,
    )
    with cli_secret_context(*_extract_config_secrets(config)):
        return ImednetSDK(config=config)


@dataclass
class SessionState:
    """Persisted non-PHI session context shared between CLI and TUI."""

    active_profile: str | None = None
    study_by_profile: dict[str, str] = field(default_factory=dict)
    batches_by_profile: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def study_for(
        self,
        profile_name: str | None,
        *,
        allow_active_fallback: bool = True,
    ) -> str | None:
        """Return the persisted ``study_key`` for *profile_name*, or ``None``."""
        if isinstance(profile_name, str) and profile_name.strip():
            key = profile_name.strip()
        elif allow_active_fallback:
            key = (self.active_profile or DEFAULT_PROFILE_NAME).strip()
        else:
            return None
        val = self.study_by_profile.get(key)
        return val if isinstance(val, str) and val.strip() else None

    def batches_for(self, profile_name: str | None, study_key: str | None) -> list[str]:
        """Return persisted non-PHI batch IDs for ``(profile_name, study_key)``."""
        if not study_key or not study_key.strip():
            return []
        prof_key = (profile_name or self.active_profile or DEFAULT_PROFILE_NAME).strip()
        prof_batches = self.batches_by_profile.get(prof_key, {})
        raw = prof_batches.get(study_key.strip(), [])
        return list(raw)


def _sanitize_profile_id(value: str | None) -> str:
    cleaned = (value or DEFAULT_PROFILE_NAME).strip()
    return cleaned or DEFAULT_PROFILE_NAME


def _validate_safe_token(value: str, *, name: str) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        validate_path_segment(cleaned, name=name)
    except Exception:
        return None
    return cleaned


class SessionStateStore:
    """Atomic, owner-only (``0600``) store for non-PHI CLI/TUI session continuity."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path | None = None) -> None:
        """Initialize the session state store targeting *path* or the default state file."""
        self.path = path if path is not None else default_session_path()

    def load(self) -> SessionState:
        """Load persisted session state, returning an empty state if absent or unreadable."""
        if not self.path.exists():
            return SessionState()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return SessionState()
        if not isinstance(payload, dict):
            return SessionState()

        raw_active = payload.get("active_profile")
        active_profile = (
            raw_active.strip() if isinstance(raw_active, str) and raw_active.strip() else None
        )

        study_by_profile: dict[str, str] = {}
        raw_studies = payload.get("study_by_profile")
        if isinstance(raw_studies, dict):
            for prof, study in raw_studies.items():
                if isinstance(prof, str) and isinstance(study, str):
                    safe_study = _validate_safe_token(study, name="study_key")
                    if prof.strip() and safe_study is not None:
                        study_by_profile[prof.strip()] = safe_study

        batches_by_profile: dict[str, dict[str, list[str]]] = {}
        raw_batches = payload.get("batches_by_profile")
        if isinstance(raw_batches, dict):
            for prof, by_study in raw_batches.items():
                if not isinstance(prof, str) or not prof.strip() or not isinstance(by_study, dict):
                    continue
                cleaned_studies: dict[str, list[str]] = {}
                for study, batch_list in by_study.items():
                    if not isinstance(study, str) or not isinstance(batch_list, list):
                        continue
                    safe_study = _validate_safe_token(study, name="study_key")
                    if safe_study is None:
                        continue
                    safe_batches: list[str] = []
                    for item in batch_list:
                        if isinstance(item, str):
                            safe_batch = _validate_safe_token(item, name="batch_id")
                            if safe_batch is not None and safe_batch not in safe_batches:
                                safe_batches.append(safe_batch)
                    if safe_batches:
                        cleaned_studies[safe_study] = safe_batches
                if cleaned_studies:
                    batches_by_profile[prof.strip()] = cleaned_studies

        return SessionState(
            active_profile=active_profile,
            study_by_profile=study_by_profile,
            batches_by_profile=batches_by_profile,
        )

    def save(self, state: SessionState) -> None:
        """Atomically persist *state* with owner-only ``0600`` permissions."""
        parent = self.path.parent
        _ensure_private_parent_dir(parent, is_dedicated_default=_is_default_session_dir(parent))

        sanitized_studies: dict[str, str] = {}
        for prof, study in state.study_by_profile.items():
            safe_study = _validate_safe_token(study, name="study_key")
            if prof.strip() and safe_study is not None:
                sanitized_studies[prof.strip()] = safe_study

        sanitized_batches: dict[str, dict[str, list[str]]] = {}
        for prof, by_study in state.batches_by_profile.items():
            if not prof.strip():
                continue
            cleaned_studies: dict[str, list[str]] = {}
            for study, batch_list in by_study.items():
                safe_study = _validate_safe_token(study, name="study_key")
                if safe_study is None:
                    continue
                safe_batches = [
                    safe_b
                    for b in batch_list
                    if (safe_b := _validate_safe_token(b, name="batch_id")) is not None
                ]
                if safe_batches:
                    cleaned_studies[safe_study] = list(dict.fromkeys(safe_batches))
            if cleaned_studies:
                sanitized_batches[prof.strip()] = cleaned_studies

        payload: dict[str, Any] = {
            "version": self.SCHEMA_VERSION,
            "active_profile": state.active_profile.strip() if state.active_profile else None,
            "study_by_profile": sanitized_studies,
            "batches_by_profile": sanitized_batches,
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            prefix=".session-",
            suffix=".tmp",
            dir=str(parent),
        )
        tmp_path = Path(tmp_name)
        try:
            if os.name != "nt":
                os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
            if os.name != "nt":
                os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

    def record_active_profile(self, profile_name: str) -> SessionState:
        """Persist *profile_name* as the active profile."""
        state = self.load()
        state.active_profile = _sanitize_profile_id(profile_name)
        self.save(state)
        return state

    def record_active_study(self, profile_name: str, study_key: str) -> SessionState:
        """Persist *study_key* as the active study for *profile_name*."""
        safe_study = _validate_safe_token(study_key, name="study_key")
        state = self.load()
        prof = _sanitize_profile_id(profile_name)
        state.active_profile = prof
        if safe_study is not None:
            state.study_by_profile[prof] = safe_study
        self.save(state)
        return state

    def record_batches(
        self,
        profile_name: str,
        study_key: str,
        batch_ids: list[str],
    ) -> SessionState:
        """Persist validated non-PHI *batch_ids* for ``(profile_name, study_key)``."""
        safe_study = _validate_safe_token(study_key, name="study_key")
        state = self.load()
        prof = _sanitize_profile_id(profile_name)
        if safe_study is not None:
            safe_batches = [
                safe_b
                for b in batch_ids
                if (safe_b := _validate_safe_token(b, name="batch_id")) is not None
            ]
            prof_map = state.batches_by_profile.setdefault(prof, {})
            if safe_batches:
                prof_map[safe_study] = list(dict.fromkeys(safe_batches))
            else:
                prof_map.pop(safe_study, None)
        self.save(state)
        return state

    def clear_active_profile(self) -> str | None:
        """Clear ``active_profile`` if present in ``session.json`` and return the previous value."""
        if not self.path.exists():
            return None
        state = self.load()
        previous = state.active_profile
        if previous is None:
            return None
        state.active_profile = None
        self.save(state)
        return previous

    def clear_active_study(self, profile_name: str | None = None) -> str | None:
        """Remove persisted ``study_key`` for *profile_name* (or default) and return it."""
        if not self.path.exists():
            return None
        state = self.load()
        prof = _sanitize_profile_id(profile_name)
        removed = state.study_by_profile.pop(prof, None)
        if removed is None:
            return None
        self.save(state)
        return removed

    def remove_profile(self, profile_name: str) -> bool:
        """Remove *profile_name* from session state (active profile, studies, and batches)."""
        if not self.path.exists():
            return False
        prof = profile_name.strip()
        if not prof:
            return False
        state = self.load()
        changed = False
        if state.active_profile == prof:
            state.active_profile = None
            changed = True
        if state.study_by_profile.pop(prof, None) is not None:
            changed = True
        if state.batches_by_profile.pop(prof, None) is not None:
            changed = True
        if changed:
            self.save(state)
        return changed

    def resolve_study_key(
        self,
        profile_name: str | None = None,
        *,
        allow_active_fallback: bool = True,
    ) -> str | None:
        """Return persisted ``study_key`` for *profile_name* (or active profile), if present."""
        if not self.path.exists():
            return None
        state = self.load()
        return state.study_for(profile_name, allow_active_fallback=allow_active_fallback)


def load_session_state(path: Path | None = None) -> SessionState:
    """Load persisted session state from *path* or the default user state path."""
    return SessionStateStore(path).load()
