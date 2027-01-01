"""Unified TOML profile registry and persisted active study context.

Stores named profiles and active selection in ``~/.imednet/config.toml`` by default,
honoring ``IMEDNET_CONFIG_FILE`` and ``XDG_CONFIG_HOME/imednet/config.toml`` overrides.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import stat
import tempfile
import tomllib
import warnings
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from imednet.errors.validation import ConfigurationError
from imednet.utils.validators import parse_bool

__all__ = [
    "CONFIG_FILE_ENV",
    "PROFILE_ENV",
    "ConfigRegistry",
    "EnvironmentTier",
    "ProfileConfig",
    "clear_active_profile",
    "clear_active_study",
    "default_config_path",
    "load_config_registry",
    "normalize_environment_tier",
    "remove_profile",
    "resolve_active_profile_scope",
    "resolve_ambient_profile_config",
    "resolve_profile_aware_study_key",
    "save_config_registry",
    "set_active_profile",
    "set_active_study",
    "upsert_profile",
]

EnvironmentTier = Literal["PROD", "UAT", "STAGING", "SIM"]

_ENVIRONMENT_TIER_ALIASES: dict[str, EnvironmentTier] = {
    "prod": "PROD",
    "production": "PROD",
    "live": "PROD",
    "uat": "UAT",
    "validation": "UAT",
    "val": "UAT",
    "staging": "STAGING",
    "stage": "STAGING",
    "qa": "STAGING",
    "dev": "STAGING",
    "development": "STAGING",
    "sandbox": "STAGING",
    "test": "STAGING",
    "sim": "SIM",
    "simulation": "SIM",
    "offline": "SIM",
}

CONFIG_FILE_ENV = "IMEDNET_CONFIG_FILE"
PROFILE_ENV = "IMEDNET_PROFILE"

_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MASKED_VALUE = "********"


def normalize_environment_tier(value: str | None) -> EnvironmentTier | None:
    """Normalize an explicit environment tier or alias to canonical uppercase.

    Returns ``None`` when *value* is ``None`` or blank. Raises :class:`ConfigurationError`
    for any non-empty unrecognized tier string or non-string value.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigurationError(
            f"Invalid profile environment tier {value!r}; expected one of: PROD, UAT, STAGING, SIM"
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    canonical = _ENVIRONMENT_TIER_ALIASES.get(cleaned.lower())
    if canonical is None:
        raise ConfigurationError(
            f"Invalid profile environment tier {value!r}; expected one of: PROD, UAT, STAGING, SIM"
        )
    return canonical


def _validate_study_key(value: str, *, name: str) -> None:
    """Validate a study key path segment without eager heavy imports."""
    from imednet.utils.url import validate_path_segment

    validate_path_segment(value, name=name)


def _validate_profile_name(name: str) -> str:
    """Validate a profile name against empty values and path traversal."""
    cleaned = name.strip()
    if not cleaned:
        raise ConfigurationError("Profile name must not be empty")
    from imednet.errors.validation import PathTraversalValidationError
    from imednet.utils.security import validate_profile_name

    try:
        validate_profile_name(cleaned)
    except (PathTraversalValidationError, ValueError) as exc:
        raise ConfigurationError(f"Invalid profile name {cleaned!r}: {exc}") from None
    return cleaned


def default_config_path() -> Path:
    """Return the path to the unified TOML profile configuration file.

    Precedence:
    1. ``IMEDNET_CONFIG_FILE`` environment variable (if set and non-empty).
    2. ``$XDG_CONFIG_HOME/imednet/config.toml`` (if ``XDG_CONFIG_HOME`` is set and non-empty).
    3. ``~/.imednet/config.toml``.
    """
    override = os.environ.get(CONFIG_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        return Path(xdg_config).expanduser() / "imednet" / "config.toml"
    return Path.home() / ".imednet" / "config.toml"


def _matches_any_directory(parent: Path, candidates: Iterable[Path]) -> bool:
    """Return True when *parent* resolves to any directory in *candidates*."""
    try:
        resolved_parent = parent.resolve()
    except OSError:
        return False
    for candidate in candidates:
        try:
            if resolved_parent == candidate.resolve():
                return True
        except OSError:
            continue
    return False


def _is_default_config_dir(parent: Path) -> bool:
    """Return True when *parent* matches a dedicated default ``imednet`` config directory."""
    candidates: list[Path] = []
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        with contextlib.suppress(OSError, RuntimeError):
            candidates.append(Path(xdg_config).expanduser() / "imednet")
    with contextlib.suppress(OSError, RuntimeError):
        candidates.append(Path.home() / ".imednet")
    return _matches_any_directory(parent, candidates)


def _ensure_private_parent_dir(parent: Path, *, is_dedicated_default: bool) -> None:
    """Create *parent* and apply ``0700`` on POSIX only to newly created or dedicated dirs."""
    missing_ancestors: list[Path] = []
    if os.name == "posix":
        probe = parent
        while not probe.exists() and probe != probe.parent:
            missing_ancestors.append(probe)
            probe = probe.parent

    parent.mkdir(mode=stat.S_IRWXU, parents=True, exist_ok=True)
    if os.name != "posix":
        return

    for created_dir in reversed(missing_ancestors):
        with contextlib.suppress(OSError):
            os.chmod(created_dir, stat.S_IRWXU)
    if is_dedicated_default and parent not in missing_ancestors:
        with contextlib.suppress(OSError):
            os.chmod(parent, stat.S_IRWXU)


@dataclass(frozen=True)
class ProfileConfig:
    """Configuration settings for a named profile stored in ``config.toml``."""

    name: str
    base_url: str | None = None
    api_key: str | None = None
    security_key: str | None = None
    oidc_token: str | None = None
    study_key: str | None = None
    timeout: float | None = None
    strict_mode: bool | None = None
    simulation_mode: bool | None = None
    result_resolution_policy: str | None = None
    environment: str | None = None
    auth_mode: str | None = None
    env_file: str | None = None
    api_key_env: str | None = None
    security_key_env: str | None = None
    oidc_token_env: str | None = None
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_algorithms: tuple[str, ...] | None = None
    oidc_public_key_env: str | None = None
    oidc_leeway: float | None = None

    def __repr__(self) -> str:
        """Return a safe representation with all credential fields masked."""
        api_key_repr = _MASKED_VALUE if self.api_key else None
        sec_key_repr = _MASKED_VALUE if self.security_key else None
        oidc_repr = _MASKED_VALUE if self.oidc_token else None
        return (
            f"ProfileConfig(name={self.name!r}, base_url={self.base_url!r}, "
            f"api_key={api_key_repr!r}, security_key={sec_key_repr!r}, "
            f"oidc_token={oidc_repr!r}, study_key={self.study_key!r}, "
            f"timeout={self.timeout!r}, strict_mode={self.strict_mode!r}, "
            f"simulation_mode={self.simulation_mode!r}, "
            f"result_resolution_policy={self.result_resolution_policy!r}, "
            f"environment={self.environment!r}, auth_mode={self.auth_mode!r}, "
            f"env_file={self.env_file!r}, api_key_env={self.api_key_env!r}, "
            f"security_key_env={self.security_key_env!r}, "
            f"oidc_token_env={self.oidc_token_env!r}, "
            f"oidc_issuer={self.oidc_issuer!r}, oidc_audience={self.oidc_audience!r}, "
            f"oidc_jwks_url={self.oidc_jwks_url!r}, "
            f"oidc_algorithms={self.oidc_algorithms!r}, "
            f"oidc_public_key_env={self.oidc_public_key_env!r}, "
            f"oidc_leeway={self.oidc_leeway!r})"
        )

    def to_redacted_dict(self, *, active: bool = False) -> dict[str, Any]:
        """Return a display-safe dictionary with secret fields masked."""
        result: dict[str, Any] = {
            "name": self.name,
            "active": active,
            "base_url": self.base_url,
            "api_key": _MASKED_VALUE if self.api_key else None,
            "security_key": _MASKED_VALUE if self.security_key else None,
            "oidc_token": _MASKED_VALUE if self.oidc_token else None,
            "study_key": self.study_key,
            "timeout": self.timeout,
            "strict_mode": self.strict_mode,
            "simulation_mode": self.simulation_mode,
            "result_resolution_policy": self.result_resolution_policy,
        }
        optional_meta: tuple[tuple[str, Any], ...] = (
            ("environment", self.environment),
            ("auth_mode", self.auth_mode),
            ("env_file", self.env_file),
            ("api_key_env", self.api_key_env),
            ("security_key_env", self.security_key_env),
            ("oidc_token_env", self.oidc_token_env),
            ("oidc_issuer", self.oidc_issuer),
            ("oidc_audience", self.oidc_audience),
            ("oidc_jwks_url", self.oidc_jwks_url),
            (
                "oidc_algorithms",
                list(self.oidc_algorithms) if self.oidc_algorithms is not None else None,
            ),
            ("oidc_public_key_env", self.oidc_public_key_env),
            ("oidc_leeway", self.oidc_leeway),
        )
        for key, value in optional_meta:
            if value is not None:
                result[key] = value
        return result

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


@dataclass
class ConfigRegistry:
    """In-memory representation of ``config.toml``."""

    active_profile: str | None = None
    active_study: str | None = None
    profiles: dict[str, ProfileConfig] = field(default_factory=dict)
    source_path: Path | None = None

    def get(self, name: str) -> ProfileConfig | None:
        """Return the profile matching *name*, or ``None`` if not defined."""
        return self.profiles.get(name.strip())

    def names(self) -> tuple[str, ...]:
        """Return configured profile names in sorted order."""
        return tuple(sorted(self.profiles))

    def resolve_profile(
        self, requested: str | None = None
    ) -> tuple[str | None, ProfileConfig | None]:
        """Resolve a profile by explicit name or ``active_profile``.

        Raises:
            ConfigurationError: If an explicitly requested profile (or configured
                ``active_profile``) does not exist in this registry.
        """
        if requested is not None and requested.strip():
            target_name = requested.strip()
            spec = self.profiles.get(target_name)
            if spec is None:
                location = f" in '{self.source_path}'" if self.source_path else ""
                raise ConfigurationError(f"Profile {target_name!r} is not defined{location}")
            return target_name, spec

        if self.active_profile:
            spec = self.profiles.get(self.active_profile)
            if spec is None:
                location = f" in '{self.source_path}'" if self.source_path else ""
                raise ConfigurationError(
                    f"Active profile {self.active_profile!r} is not defined{location}"
                )
            return self.active_profile, spec

        return None, None

    def resolve_study_key(self, profile_name: str | None = None) -> str | None:
        """Resolve the persisted study key for *profile_name* or top-level ``active_study``.

        Named profiles never inherit top-level ``active_study``: when *profile_name*
        or ``active_profile`` is set, only that profile's ``study_key`` is returned
        (or ``None`` when absent or unknown). Top-level ``active_study`` is reserved
        strictly for unprofiled resolution when neither *profile_name* nor
        ``active_profile`` is set.
        """
        target = (
            profile_name.strip()
            if isinstance(profile_name, str) and profile_name.strip()
            else (
                self.active_profile.strip()
                if isinstance(self.active_profile, str) and self.active_profile.strip()
                else None
            )
        )
        if target:
            profile = self.profiles.get(target)
            return profile.study_key if profile and profile.study_key else None
        return self.active_study


def _clean_optional_str(
    mapping: Mapping[str, Any],
    key: str,
    *,
    context: str,
) -> str | None:
    raw = mapping.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigurationError(f"{context} field {key!r} must be a string")
    cleaned = raw.strip()
    return cleaned or None


def _clean_optional_float(
    mapping: Mapping[str, Any],
    key: str,
    *,
    context: str,
    allow_zero: bool = False,
) -> float | None:
    raw = mapping.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigurationError(f"{context} field {key!r} must be a number")
    val = float(raw)
    if not math.isfinite(val):
        raise ConfigurationError(f"{context} field {key!r} must be a finite number")
    if allow_zero:
        if val < 0:
            raise ConfigurationError(f"{context} field {key!r} must be non-negative")
    elif val <= 0:
        raise ConfigurationError(f"{context} field {key!r} must be positive")
    return val


def _clean_optional_bool(
    mapping: Mapping[str, Any],
    key: str,
    *,
    context: str,
) -> bool | None:
    raw = mapping.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return parse_bool(raw, strict=True)
    raise ConfigurationError(f"{context} field {key!r} must be a boolean")


def _clean_optional_str_tuple(
    mapping: Mapping[str, Any],
    key: str,
    *,
    context: str,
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
    raise ConfigurationError(f"{context} field {key!r} must be a string or list of strings")


def _parse_profile_table(name: str, entry: Any) -> ProfileConfig:
    cleaned_name = _validate_profile_name(name)
    if not isinstance(entry, Mapping):
        raise ConfigurationError(f"Profile {cleaned_name!r} must be a TOML table")
    ctx = f"Profile {cleaned_name!r}"
    study_key = _clean_optional_str(entry, "study_key", context=ctx) or _clean_optional_str(
        entry, "default_study", context=ctx
    )
    if study_key is not None:
        _validate_study_key(study_key, name="study_key")
    simulation_mode = _clean_optional_bool(entry, "simulation_mode", context=ctx)
    if simulation_mode is None:
        simulation_mode = _clean_optional_bool(entry, "simulation", context=ctx)
    raw_environment = _clean_optional_str(entry, "environment", context=ctx) or _clean_optional_str(
        entry, "tier", context=ctx
    )
    environment = normalize_environment_tier(raw_environment)
    api_key = _clean_optional_str(entry, "api_key", context=ctx)
    security_key = _clean_optional_str(entry, "security_key", context=ctx)
    oidc_token = _clean_optional_str(entry, "oidc_token", context=ctx)
    if api_key is not None or security_key is not None or oidc_token is not None:
        warnings.warn(
            f"Profile {cleaned_name!r} in config.toml contains deprecated plaintext "
            "credentials; migrate to the persistent credential store with "
            f"'imednet auth login --profile {cleaned_name}'.",
            DeprecationWarning,
            stacklevel=3,
        )
    return ProfileConfig(
        name=cleaned_name,
        base_url=_clean_optional_str(entry, "base_url", context=ctx),
        api_key=api_key,
        security_key=security_key,
        oidc_token=oidc_token,
        study_key=study_key,
        timeout=_clean_optional_float(entry, "timeout", context=ctx),
        strict_mode=_clean_optional_bool(entry, "strict_mode", context=ctx),
        simulation_mode=simulation_mode,
        result_resolution_policy=_clean_optional_str(
            entry, "result_resolution_policy", context=ctx
        ),
        environment=environment,
        auth_mode=_clean_optional_str(entry, "auth_mode", context=ctx),
        env_file=_clean_optional_str(entry, "env_file", context=ctx),
        api_key_env=_clean_optional_str(entry, "api_key_env", context=ctx),
        security_key_env=_clean_optional_str(entry, "security_key_env", context=ctx),
        oidc_token_env=_clean_optional_str(entry, "oidc_token_env", context=ctx),
        oidc_issuer=_clean_optional_str(entry, "oidc_issuer", context=ctx),
        oidc_audience=_clean_optional_str(entry, "oidc_audience", context=ctx),
        oidc_jwks_url=_clean_optional_str(entry, "oidc_jwks_url", context=ctx),
        oidc_algorithms=_clean_optional_str_tuple(entry, "oidc_algorithms", context=ctx),
        oidc_public_key_env=_clean_optional_str(entry, "oidc_public_key_env", context=ctx),
        oidc_leeway=_clean_optional_float(entry, "oidc_leeway", context=ctx, allow_zero=True),
    )


def load_config_registry(path: Path | str | None = None) -> ConfigRegistry:
    """Load the unified TOML profile registry from *path* or :func:`default_config_path`.

    Returns an empty :class:`ConfigRegistry` when the config file does not exist.
    """
    target = Path(path).expanduser() if path is not None else default_config_path()
    if not target.exists():
        return ConfigRegistry(source_path=target)

    try:
        raw_bytes = target.read_bytes()
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(
            f"Failed to read config file at '{target}': {type(exc).__name__}"
        ) from None

    active_profile = _clean_optional_str(parsed, "active_profile", context="Config")
    if active_profile is not None:
        active_profile = _validate_profile_name(active_profile)
    active_study = _clean_optional_str(parsed, "active_study", context="Config")
    if active_study is not None:
        _validate_study_key(active_study, name="active_study")

    raw_profiles = parsed.get("profiles", {})
    if not isinstance(raw_profiles, Mapping):
        raise ConfigurationError("Config '[profiles]' section must be a TOML table")

    profiles: dict[str, ProfileConfig] = {}
    for prof_name, prof_entry in raw_profiles.items():
        spec = _parse_profile_table(str(prof_name), prof_entry)
        profiles[spec.name] = spec

    return ConfigRegistry(
        active_profile=active_profile,
        active_study=active_study,
        profiles=profiles,
        source_path=target,
    )


def resolve_ambient_profile_config(
    profile: str | None = None,
) -> tuple[str | None, str | None]:
    """Read-only lookup of ``(profile_name, base_url)`` from env and ``config.toml``.

    Checks *profile*, then ``IMEDNET_PROFILE``, then ``config.toml`` ``active_profile``
    without creating directories or requiring SDK credentials. Returns ``(None, None)``
    when no profile is selected and ``config.toml`` does not exist.
    """
    requested = (
        profile.strip()
        if isinstance(profile, str) and profile.strip()
        else (os.environ.get(PROFILE_ENV, "").strip() or None)
    )
    target = default_config_path()
    if not target.exists():
        return requested, None

    try:
        registry = load_config_registry(target)
    except ConfigurationError:
        return requested, None

    if requested is not None:
        spec = registry.get(requested)
        return requested, (spec.base_url if spec is not None else None)

    if registry.active_profile:
        spec = registry.get(registry.active_profile)
        if spec is not None:
            return registry.active_profile, spec.base_url

    return None, None


def _normalize_study_token(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def resolve_active_profile_scope(
    profile: str | None = None,
    *,
    registry: ConfigRegistry | None = None,
    config_file: Path | str | None = None,
    load_registry: bool = False,
) -> tuple[str | None, ConfigRegistry | None]:
    """Resolve the active profile scope and optional ``ConfigRegistry``.

    Precedence:
    1. Explicit *profile* argument.
    2. Active ``profile_context`` (:func:`imednet.core.context.get_profile_context`).
    3. Shell ``IMEDNET_PROFILE`` environment variable.
    4. ``config.toml`` ``active_profile``.
    """
    from imednet.core.context import get_profile_context

    active_profile = (
        _normalize_study_token(profile)
        or _normalize_study_token(get_profile_context())
        or _normalize_study_token(os.environ.get(PROFILE_ENV))
    )

    resolved_registry = registry
    if resolved_registry is None and (active_profile is None or load_registry):
        target = (
            Path(config_file).expanduser() if config_file is not None else default_config_path()
        )
        if target.exists():
            try:
                resolved_registry = load_config_registry(target)
            except (ConfigurationError, OSError):
                resolved_registry = None

    if active_profile is None and resolved_registry is not None:
        active_profile = _normalize_study_token(resolved_registry.active_profile)

    return active_profile, resolved_registry


def resolve_profile_aware_study_key(
    *,
    profile: str | None = None,
    include_registry: bool = True,
    registry: ConfigRegistry | None = None,
    dotenv_values: Mapping[str, str] | None = None,
    session_lookup: Callable[[str | None], str | None] | None = None,
) -> str | None:
    """Resolve fallback study key using explicit profiled vs. unprofiled rules.

    Two explicit fallback modes are enforced:

    - **Profiled mode** (explicit ``profile``, ``profile_context``, ``IMEDNET_PROFILE``,
      or ``config.toml`` ``active_profile``): consults only the active profile's
      ``config.toml`` ``study_key`` and profile-scoped ``session_lookup(active_profile)``.
      Never reads ``.env`` values, top-level ``active_study``, or another profile's session.
    - **Unprofiled mode** (none of the above set): consults top-level ``active_study``,
      unprofiled ``session_lookup(None)``, and local ``.env`` ``IMEDNET_STUDY_KEY``.
    """
    active_profile, resolved_registry = resolve_active_profile_scope(
        profile=profile,
        registry=registry,
        load_registry=include_registry,
    )

    toml_study = (
        _normalize_study_token(resolved_registry.resolve_study_key(active_profile))
        if include_registry and resolved_registry is not None
        else None
    )
    if toml_study is not None:
        return toml_study

    if session_lookup is not None:
        session_study = _normalize_study_token(session_lookup(active_profile))
        if session_study is not None:
            return session_study

    if active_profile is not None:
        return None

    if dotenv_values is None:
        from imednet.config import get_dotenv_context

        dotenv_values = get_dotenv_context()
    return _normalize_study_token(dotenv_values.get("IMEDNET_STUDY_KEY"))


def _format_toml_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.match(key):
        return key
    return json.dumps(key)


def _format_toml_value(value: str | float | bool | tuple[str, ...]) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, tuple):
        return "[" + ", ".join(json.dumps(item) for item in value) + "]"
    return json.dumps(value)


def _serialize_registry_toml(registry: ConfigRegistry) -> str:
    lines: list[str] = []
    if registry.active_profile:
        lines.append(f"active_profile = {_format_toml_value(registry.active_profile)}")
    if registry.active_study:
        lines.append(f"active_study = {_format_toml_value(registry.active_study)}")

    for name in sorted(registry.profiles):
        profile = registry.profiles[name]
        if lines:
            lines.append("")
        lines.append(f"[profiles.{_format_toml_key(name)}]")
        fields: tuple[tuple[str, str | float | bool | tuple[str, ...] | None], ...] = (
            ("base_url", profile.base_url),
            ("study_key", profile.study_key),
            ("timeout", profile.timeout),
            ("strict_mode", profile.strict_mode),
            ("simulation_mode", profile.simulation_mode),
            ("result_resolution_policy", profile.result_resolution_policy),
            ("environment", profile.environment),
            ("auth_mode", profile.auth_mode),
            ("env_file", profile.env_file),
            ("api_key_env", profile.api_key_env),
            ("security_key_env", profile.security_key_env),
            ("oidc_token_env", profile.oidc_token_env),
            ("oidc_issuer", profile.oidc_issuer),
            ("oidc_audience", profile.oidc_audience),
            ("oidc_jwks_url", profile.oidc_jwks_url),
            ("oidc_algorithms", profile.oidc_algorithms),
            ("oidc_public_key_env", profile.oidc_public_key_env),
            ("oidc_leeway", profile.oidc_leeway),
        )
        for field_name, field_val in fields:
            if field_val is not None:
                lines.append(f"{field_name} = {_format_toml_value(field_val)}")

    return ("\n".join(lines) + "\n") if lines else ""


def save_config_registry(
    registry: ConfigRegistry,
    path: Path | str | None = None,
) -> Path:
    """Atomically write *registry* to *path* (or ``default_config_path()``) with ``0600`` mode."""
    target = (
        Path(path).expanduser()
        if path is not None
        else (registry.source_path if registry.source_path is not None else default_config_path())
    )
    parent = target.parent
    _ensure_private_parent_dir(parent, is_dedicated_default=_is_default_config_dir(parent))

    serialized = _serialize_registry_toml(registry)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".config-",
        suffix=".toml.tmp",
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
        os.replace(tmp_path, target)
        if os.name != "nt":
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    registry.source_path = target
    return target


def upsert_profile(
    profile: ProfileConfig,
    *,
    activate: bool = False,
    path: Path | str | None = None,
) -> ConfigRegistry:
    """Insert or update *profile* in ``config.toml`` and save atomically."""
    cleaned_name = _validate_profile_name(profile.name)
    if profile.study_key is not None:
        _validate_study_key(profile.study_key, name="study_key")
    validated_leeway = _clean_optional_float(
        {"oidc_leeway": profile.oidc_leeway},
        "oidc_leeway",
        context=f"Profile {cleaned_name!r}",
        allow_zero=True,
    )
    normalized_environment = normalize_environment_tier(profile.environment)
    normalized = replace(
        profile,
        name=cleaned_name,
        environment=normalized_environment,
        oidc_leeway=validated_leeway,
    )
    registry = load_config_registry(path)
    registry.profiles[cleaned_name] = normalized
    if activate:
        registry.active_profile = cleaned_name
    save_config_registry(registry, path)
    return registry


def set_active_profile(
    name: str,
    *,
    path: Path | str | None = None,
) -> ConfigRegistry:
    """Set ``active_profile`` in ``config.toml`` to an existing profile *name*."""
    cleaned = _validate_profile_name(name)
    registry = load_config_registry(path)
    if cleaned not in registry.profiles:
        raise ConfigurationError(f"Profile {cleaned!r} is not defined in '{registry.source_path}'")
    registry.active_profile = cleaned
    save_config_registry(registry, path)
    return registry


def clear_active_profile(
    *,
    path: Path | str | None = None,
) -> tuple[ConfigRegistry, str | None]:
    """Clear ``active_profile`` in ``config.toml`` while preserving saved profiles.

    Returns:
        Tuple of ``(registry, previous_active_profile)`` where ``previous_active_profile``
        is ``None`` when no profile was active (idempotent no-op).
    """
    registry = load_config_registry(path)
    previous = registry.active_profile
    if previous is None:
        return registry, None
    registry.active_profile = None
    save_config_registry(registry, path)
    return registry, previous


def remove_profile(
    name: str,
    *,
    path: Path | str | None = None,
) -> ConfigRegistry:
    """Remove *name* from ``config.toml``, clearing ``active_profile`` if it matched."""
    cleaned = _validate_profile_name(name)
    registry = load_config_registry(path)
    if cleaned not in registry.profiles:
        raise ConfigurationError(f"Profile {cleaned!r} is not defined in '{registry.source_path}'")
    del registry.profiles[cleaned]
    if registry.active_profile == cleaned:
        registry.active_profile = None
    save_config_registry(registry, path)
    return registry


def _resolve_study_target_profile(
    registry: ConfigRegistry,
    profile: str | None = None,
) -> str | None:
    """Resolve the target profile for study mutations (explicit > env > active)."""
    requested_profile = (
        profile.strip()
        if isinstance(profile, str) and profile.strip()
        else (os.environ.get(PROFILE_ENV, "").strip() or None)
    )

    if requested_profile:
        if requested_profile not in registry.profiles:
            raise ConfigurationError(
                f"Profile {requested_profile!r} is not defined in '{registry.source_path}'"
            )
        return requested_profile
    if registry.active_profile and registry.active_profile in registry.profiles:
        return registry.active_profile
    return None


def set_active_study(
    study_key: str,
    *,
    profile: str | None = None,
    path: Path | str | None = None,
) -> tuple[ConfigRegistry, str | None]:
    """Persist *study_key* on the active/selected profile, or top-level ``active_study``.

    Returns:
        Tuple of ``(updated_registry, target_profile_name)`` where ``target_profile_name``
        is ``None`` when persisted to top-level ``active_study``.
    """
    cleaned_study = study_key.strip()
    _validate_study_key(cleaned_study, name="study_key")
    registry = load_config_registry(path)
    target_profile = _resolve_study_target_profile(registry, profile)

    if target_profile is not None:
        existing = registry.profiles[target_profile]
        registry.profiles[target_profile] = replace(existing, study_key=cleaned_study)
    else:
        registry.active_study = cleaned_study

    save_config_registry(registry, path)
    return registry, target_profile


def clear_active_study(
    *,
    profile: str | None = None,
    path: Path | str | None = None,
) -> tuple[ConfigRegistry, str | None, str | None]:
    """Clear the persisted study on the active/selected profile, or top-level ``active_study``.

    Returns:
        Tuple of ``(registry, target_profile_name, previous_study_key)`` where
        ``target_profile_name`` is ``None`` for top-level ``active_study`` and
        ``previous_study_key`` is ``None`` when no study was set (idempotent no-op).
    """
    registry = load_config_registry(path)
    target_profile = _resolve_study_target_profile(registry, profile)

    if target_profile is not None:
        existing = registry.profiles[target_profile]
        previous_study = existing.study_key
        if previous_study is None:
            return registry, target_profile, None
        registry.profiles[target_profile] = replace(existing, study_key=None)
    else:
        previous_study = registry.active_study
        if previous_study is None:
            return registry, None, None
        registry.active_study = None

    save_config_registry(registry, path)
    return registry, target_profile, previous_study
