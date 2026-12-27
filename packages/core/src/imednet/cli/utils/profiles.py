"""Opt-in named profile resolution and atomic user-local session state for CLI and TUI."""

from __future__ import annotations

import contextlib
import json
import math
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

from imednet.auth.credentials import CredentialSource
from imednet.config import Config, OIDCVerificationConfig, merge_config_overrides
from imednet.constants import DEFAULT_BASE_URL
from imednet.errors.validation import ConfigurationError
from imednet.profiles import (
    ProfileConfig,
    _clean_optional_float,
    default_config_path,
    load_config_registry,
)
from imednet.utils.url import validate_path_segment
from imednet.utils.validators import parse_bool

if TYPE_CHECKING:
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

EnvironmentTier = Literal["PROD", "UAT", "STAGING", "SIM"]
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


def infer_environment_tier(
    base_url: str | None = None,
    *,
    simulation: bool = False,
    explicit: str | None = None,
) -> EnvironmentTier:
    """Classify an endpoint into ``PROD``, ``UAT``, ``STAGING``, or ``SIM``."""
    if simulation:
        return "SIM"
    if explicit and explicit.strip():
        normalized = explicit.strip().lower()
        if normalized in {"sim", "simulation", "offline"}:
            return "SIM"
        if normalized in {"uat", "validation", "val"}:
            return "UAT"
        if normalized in {"staging", "stage", "qa", "dev", "development", "sandbox", "test"}:
            return "STAGING"
        if normalized in {"prod", "production", "live"}:
            return "PROD"
        raise ConfigurationError(
            f"Invalid profile environment tier {explicit!r}; "
            "expected one of: PROD, UAT, STAGING, SIM"
        )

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
    if explicit and explicit.strip():
        normalized = explicit.strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in {"sim", "simulation"}:
            return AUTH_MODE_SIM
        if normalized in {"oidc", "bearer", "token"}:
            return AUTH_MODE_OIDC
        if normalized in {"api_key", "apikey", "keys"}:
            return AUTH_MODE_API_KEY
        raise ConfigurationError(
            f"Invalid profile auth_mode {explicit!r}; expected one of: oidc, api_key, sim"
        )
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
    try:
        from dotenv import dotenv_values, find_dotenv
    except Exception:
        if env_file is not None:
            raise ConfigurationError(
                f"Cannot read profile env_file '{env_file}': python-dotenv is not available"
            ) from None
        return {}
    try:
        if env_file is not None:
            raw = dotenv_values(env_file)
        else:
            dotenv_path = find_dotenv(usecwd=True)
            raw = dotenv_values(dotenv_path) if dotenv_path else {}
    except Exception as exc:
        if env_file is not None:
            raise ConfigurationError(
                f"Failed to read profile env_file '{env_file}': {type(exc).__name__}"
            ) from None
        return {}
    return {
        str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v
    }


def _lookup_env_value(
    var_name: str,
    *,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
) -> str | None:
    """Resolve an environment variable from profile ``env_file``, ``os.environ``, or ``.env``."""
    from_profile = env_file_values.get(var_name)
    if from_profile is not None and from_profile.strip():
        return from_profile.strip()
    direct = os.environ.get(var_name)
    if direct is not None and direct.strip():
        return direct.strip()
    from_default = fallback_dotenv.get(var_name)
    if from_default is not None and from_default.strip():
        return from_default.strip()
    return None


def _lookup_profile_raw_value(
    var_name: str,
    *,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
    allow_ambient_env: bool = False,
) -> str | None:
    """Resolve a profile-scoped value preserving multiline formatting (e.g. PEM keys)."""
    from_profile = env_file_values.get(var_name)
    if from_profile is not None and from_profile.strip():
        return from_profile
    if allow_ambient_env:
        direct = os.environ.get(var_name)
        if direct is not None and direct.strip():
            return direct
        from_default = fallback_dotenv.get(var_name)
        if from_default is not None and from_default.strip():
            return from_default
    return None


def _parse_oidc_leeway_str(raw: str | None, *, profile_name: str) -> float | None:
    """Parse and validate a non-negative finite float from ``IMEDNET_OIDC_LEEWAY``."""
    if raw is None or not raw.strip():
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        raise ConfigurationError(
            f"Profile {profile_name!r} env_file 'IMEDNET_OIDC_LEEWAY' must be a number"
        ) from None
    if not math.isfinite(value):
        raise ConfigurationError(
            f"Profile {profile_name!r} env_file 'IMEDNET_OIDC_LEEWAY' must be a finite number"
        )
    if value < 0:
        raise ConfigurationError(
            f"Profile {profile_name!r} env_file 'IMEDNET_OIDC_LEEWAY' must be non-negative"
        )
    return value


def _resolve_oidc_verification(
    profile: ProfileSpec,
    *,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
) -> OIDCVerificationConfig | None:
    """Resolve optional OIDC verification metadata for *profile*."""
    oidc_issuer = (
        profile.oidc_issuer or (env_file_values.get("IMEDNET_OIDC_ISSUER") or "").strip() or None
    )
    oidc_audience = (
        profile.oidc_audience
        or (env_file_values.get("IMEDNET_OIDC_AUDIENCE") or "").strip()
        or None
    )
    oidc_jwks_url = (
        profile.oidc_jwks_url
        or (env_file_values.get("IMEDNET_OIDC_JWKS_URL") or "").strip()
        or None
    )
    env_file_algos_raw = env_file_values.get("IMEDNET_OIDC_ALGORITHMS")
    oidc_algorithms: tuple[str, ...] | None = profile.oidc_algorithms
    if oidc_algorithms is None and env_file_algos_raw and env_file_algos_raw.strip():
        parsed_algos = tuple(item.strip() for item in env_file_algos_raw.split(",") if item.strip())
        oidc_algorithms = parsed_algos or None

    if profile.oidc_public_key_env:
        oidc_public_key = _lookup_profile_raw_value(
            profile.oidc_public_key_env,
            env_file_values=env_file_values,
            fallback_dotenv=fallback_dotenv,
            allow_ambient_env=True,
        )
    else:
        oidc_public_key = _lookup_profile_raw_value(
            "IMEDNET_OIDC_PUBLIC_KEY",
            env_file_values=env_file_values,
            fallback_dotenv=fallback_dotenv,
            allow_ambient_env=False,
        )

    oidc_leeway: float | None = (
        _clean_optional_float(
            {"oidc_leeway": profile.oidc_leeway},
            "oidc_leeway",
            context=f"Profile {profile.name!r}",
            allow_zero=True,
        )
        if profile.oidc_leeway is not None
        else _parse_oidc_leeway_str(
            env_file_values.get("IMEDNET_OIDC_LEEWAY"),
            profile_name=profile.name,
        )
    )

    if any(
        value is not None
        for value in (
            oidc_issuer,
            oidc_audience,
            oidc_jwks_url,
            oidc_public_key,
            oidc_algorithms,
            oidc_leeway,
        )
    ):
        return OIDCVerificationConfig(
            issuer=oidc_issuer,
            audience=oidc_audience,
            jwks_url=oidc_jwks_url,
            public_key=oidc_public_key,
            algorithms=oidc_algorithms,
            leeway=oidc_leeway if oidc_leeway is not None else 0.0,
        )
    return None


def _clean_credential_value(value: str | None) -> str | None:
    """Return a stripped non-empty credential string, or ``None``."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _filter_credentials_for_auth_mode(
    api_key: str | None,
    security_key: str | None,
    oidc_token: str | None,
    *,
    auth_mode: AuthMode | None,
) -> tuple[str | None, str | None, str | None]:
    """Normalize credential strings and drop fields incompatible with *auth_mode*."""
    clean_api = _clean_credential_value(api_key)
    clean_sec = _clean_credential_value(security_key)
    clean_oidc = _clean_credential_value(oidc_token)
    if auth_mode == AUTH_MODE_OIDC:
        return None, None, clean_oidc
    if auth_mode == AUTH_MODE_API_KEY:
        return clean_api, clean_sec, None
    return clean_api, clean_sec, clean_oidc


def _lookup_mapping_credentials(
    mapping: Mapping[str, str],
    *,
    api_key_var: str,
    security_key_var: str,
    oidc_var: str,
    auth_mode: AuthMode | None,
) -> tuple[str | None, str | None, str | None]:
    """Read credentials from a single env-like mapping without cross-tier mixing."""
    return _filter_credentials_for_auth_mode(
        mapping.get(api_key_var),
        mapping.get(security_key_var),
        mapping.get(oidc_var),
        auth_mode=auth_mode,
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


def _resolve_profile_credentials(
    profile: ProfileSpec,
    *,
    credential_source: CredentialSource | None,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
    config_profile: ProfileConfig | None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve profile credentials strictly one tier at a time without partial-key mixing."""
    from imednet.config import _read_credential_source, _resolve_persistent_store

    api_key_var = profile.api_key_env or "IMEDNET_API_KEY"
    security_key_var = profile.security_key_env or "IMEDNET_SECURITY_KEY"
    oidc_var = profile.oidc_token_env or "IMEDNET_OIDC_TOKEN"

    # Tier 1: explicit caller-owned CredentialSource
    if credential_source is not None:
        snapshot = _read_credential_source(credential_source)
        tier_creds = _filter_credentials_for_auth_mode(
            snapshot.api_key,
            snapshot.security_key,
            snapshot.oidc_token,
            auth_mode=profile.auth_mode,
        )
        if any(tier_creds):
            return tier_creds

    # Tier 2: profile env_file -> os.environ (strictly isolated per source)
    env_tiers: tuple[Mapping[str, str], ...] = (
        (env_file_values, os.environ) if profile.env_file else (os.environ,)
    )
    for mapping in env_tiers:
        tier_creds = _lookup_mapping_credentials(
            mapping,
            api_key_var=api_key_var,
            security_key_var=security_key_var,
            oidc_var=oidc_var,
            auth_mode=profile.auth_mode,
        )
        if any(tier_creds):
            return tier_creds

    # Tier 3: legacy plaintext credentials in config.toml profile table
    if config_profile is not None:
        tier_creds = _filter_credentials_for_auth_mode(
            config_profile.api_key,
            config_profile.security_key,
            config_profile.oidc_token,
            auth_mode=profile.auth_mode,
        )
        if any(tier_creds):
            return tier_creds

    # Tier 4: persistent profile-scoped CredentialStore (OS keyring or v2 encrypted vault)
    store_profile = _resolve_persistent_store_profile(profile, config_profile=config_profile)
    persistent_store = _resolve_persistent_store(profile=store_profile)
    if persistent_store is not None:
        stored = _read_credential_source(persistent_store)
        tier_creds = _filter_credentials_for_auth_mode(
            stored.api_key,
            stored.security_key,
            stored.oidc_token,
            auth_mode=profile.auth_mode,
        )
        if any(tier_creds):
            return tier_creds

    # Tier 5: CWD .env fallback (synthetic unscoped default profile only)
    if store_profile is None and fallback_dotenv:
        tier_creds = _lookup_mapping_credentials(
            fallback_dotenv,
            api_key_var=api_key_var,
            security_key_var=security_key_var,
            oidc_var=oidc_var,
            auth_mode=profile.auth_mode,
        )
        if any(tier_creds):
            return tier_creds

    return None, None, None


def resolve_profile_config(
    profile: ProfileSpec,
    *,
    credential_source: CredentialSource | None = None,
    simulation_override: bool | None = None,
) -> Config:
    """Resolve a fresh :class:`Config` for *profile* without persisting secrets."""
    from imednet.cli._redaction import register_cli_secret_env_vars, set_active_profile_secrets

    register_cli_secret_env_vars(*profile.secret_env_vars)

    config_profile: ProfileConfig | None = None
    if profile.config_source_path is not None:
        config_profile = load_config_registry(profile.config_source_path).get(profile.name)

    effective_sim = (
        bool(simulation_override) if simulation_override is not None else profile.simulation
    )

    if effective_sim:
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

    store_profile = _resolve_persistent_store_profile(profile, config_profile=config_profile)
    env_file_values: dict[str, str] = {}
    fallback_dotenv: dict[str, str] = {}
    if profile.env_file:
        env_path = Path(profile.env_file).expanduser()
        if not env_path.exists():
            raise ConfigurationError(
                f"Profile {profile.name!r} env_file does not exist: '{env_path}'"
            )
        env_file_values = _read_dotenv_file(env_path)
    elif store_profile is None:
        fallback_dotenv = _read_dotenv_file(None)

    api_key, security_key, oidc_token = _resolve_profile_credentials(
        profile,
        credential_source=credential_source,
        env_file_values=env_file_values,
        fallback_dotenv=fallback_dotenv,
        config_profile=config_profile,
    )
    base_url = profile.base_url or _lookup_env_value(
        "IMEDNET_BASE_URL",
        env_file_values=env_file_values,
        fallback_dotenv=fallback_dotenv,
    )

    oidc_verification = (
        None
        if profile.auth_mode == AUTH_MODE_API_KEY
        else _resolve_oidc_verification(
            profile,
            env_file_values=env_file_values,
            fallback_dotenv=fallback_dotenv,
        )
    )

    set_active_profile_secrets(
        api_key,
        security_key,
        oidc_token,
        config_profile.api_key if config_profile is not None else None,
        config_profile.security_key if config_profile is not None else None,
        config_profile.oidc_token if config_profile is not None else None,
        oidc_verification.public_key
        if oidc_verification is not None and isinstance(oidc_verification.public_key, str)
        else None,
    )

    return merge_config_overrides(
        Config(),
        api_key=api_key,
        security_key=security_key,
        base_url=base_url,
        oidc_token=oidc_token,
        timeout=config_profile.timeout if config_profile is not None else None,
        strict_mode=config_profile.strict_mode if config_profile is not None else None,
        oidc_verification=oidc_verification,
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
) -> ImednetSDK:
    """Construct a fresh :class:`ImednetSDK` bound to *profile* and fresh credentials."""
    from imednet.cli._redaction import _extract_config_secrets, cli_secret_context
    from imednet.sdk import ImednetSDK

    config = resolve_profile_config(
        profile,
        credential_source=credential_source,
        simulation_override=simulation_override,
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
        parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(parent, stat.S_IRWXU)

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
