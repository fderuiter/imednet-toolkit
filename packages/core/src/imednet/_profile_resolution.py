"""Shared core profile credential, ``env_file``, ``auth_mode``, and OIDC resolution engine.

Used by :func:`imednet.config.load_config` (CLI and SDK),
:func:`imednet.cli.utils.profiles.resolve_profile_config` (TUI), and
:func:`imednet.cli.auth._resolve_profile_status_auth` (``imednet auth status``)
so all surfaces resolve identical credentials, ``base_url``, OIDC verification,
and simulation behavior without mutating ``os.environ``.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from imednet.auth.credentials import Credentials, CredentialSource
from imednet.errors.validation import ConfigurationError
from imednet.profiles import ProfileConfig, _clean_optional_float
from imednet.utils.validators import parse_bool

if TYPE_CHECKING:
    from imednet.config import OIDCVerificationConfig

NormalizedAuthMode = Literal["oidc", "api_key", "sim"]
EnvPrecedence = Literal["shell_first", "env_file_first"]
ResolvedCredentialSource = Literal[
    "explicit",
    "credential_source",
    "environment",
    "profile",
    "store",
    "dotenv",
    "none",
]

_CLI_AUTH_MODE_MAP: dict[NormalizedAuthMode, str] = {
    "api_key": "api-key",  # pragma: allowlist secret
    "oidc": "oidc",
    "sim": "sim",
}


def clean_optional_str(value: str | None) -> str | None:
    """Return a stripped non-empty string, or ``None``."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def normalize_auth_mode(explicit: str | None) -> NormalizedAuthMode | None:
    """Validate and normalize ``auth_mode`` to ``oidc``, ``api_key``, or ``sim``."""
    cleaned = clean_optional_str(explicit)
    if cleaned is None:
        return None
    normalized = cleaned.lower().replace("-", "_").replace(" ", "_")
    if normalized in {"sim", "simulation"}:
        return "sim"
    if normalized in {"oidc", "bearer", "token"}:
        return "oidc"
    if normalized in {"api_key", "apikey", "keys"}:
        return "api_key"
    raise ConfigurationError(
        f"Invalid profile auth_mode {explicit!r}; expected one of: oidc, api_key, sim"
    )


def canonical_auth_mode_cli_value(mode: NormalizedAuthMode) -> str:
    """Return the canonical CLI/config string for *mode* (``api-key``, ``oidc``, or ``sim``)."""
    return _CLI_AUTH_MODE_MAP[mode]


def load_profile_env_file(env_file: str | Path, *, profile_name: str) -> dict[str, str]:
    """Read key/value pairs from a profile ``env_file`` without mutating ``os.environ``.

    Raises:
        ConfigurationError: If *env_file* does not exist, is not a regular file, cannot be read,
            or ``python-dotenv`` is unavailable. Never includes file contents or secret values.
    """
    env_path = Path(env_file).expanduser()
    if not env_path.exists():
        raise ConfigurationError(f"Profile {profile_name!r} env_file does not exist: '{env_path}'")
    if not env_path.is_file():
        raise ConfigurationError(
            f"Failed to read profile {profile_name!r} env_file '{env_path}': not a regular file"
        )
    try:
        from dotenv import dotenv_values
    except Exception:
        raise ConfigurationError(
            f"Cannot read profile env_file '{env_path}': python-dotenv is not available"
        ) from None
    try:
        with env_path.open("r", encoding="utf-8"):
            pass
        raw = dotenv_values(env_path)
    except Exception as exc:
        raise ConfigurationError(
            f"Failed to read profile env_file '{env_path}': {type(exc).__name__}"
        ) from None
    return {
        str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v
    }


def load_cwd_dotenv() -> dict[str, str]:
    """Read key/value pairs from a local CWD ``.env`` file without mutating ``os.environ``."""
    try:
        from dotenv import dotenv_values, find_dotenv
    except Exception:
        return {}
    try:
        dotenv_path = find_dotenv(usecwd=True)
        raw = dotenv_values(dotenv_path) if dotenv_path else {}
    except Exception:
        return {}
    return {
        str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v
    }


def parse_oidc_leeway_str(raw: str | None, *, profile_name: str) -> float | None:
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


def filter_credentials_for_auth_mode(
    api_key: str | None,
    security_key: str | None,
    oidc_token: str | None,
    *,
    auth_mode: NormalizedAuthMode | None,
) -> tuple[str | None, str | None, str | None]:
    """Normalize credential strings and drop fields incompatible with *auth_mode*."""
    clean_api = clean_optional_str(api_key)
    clean_sec = clean_optional_str(security_key)
    clean_oidc = clean_optional_str(oidc_token)
    if auth_mode == "oidc":
        return None, None, clean_oidc
    if auth_mode == "api_key":
        return clean_api, clean_sec, None
    return clean_api, clean_sec, clean_oidc


def lookup_mapping_credentials(
    mapping: Mapping[str, str],
    *,
    api_key_var: str | None,
    security_key_var: str | None,
    oidc_var: str | None,
    auth_mode: NormalizedAuthMode | None,
) -> tuple[str | None, str | None, str | None]:
    """Read credentials from a single env-like mapping without cross-tier mixing."""
    return filter_credentials_for_auth_mode(
        mapping.get(api_key_var) if api_key_var else None,
        mapping.get(security_key_var) if security_key_var else None,
        mapping.get(oidc_var) if oidc_var else None,
        auth_mode=auth_mode,
    )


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


@dataclass(frozen=True)
class ProfileResolutionSpec:
    """Normalized profile metadata accepted by the shared core profile resolver."""

    name: str
    base_url: str | None = None
    api_key: str | None = None
    security_key: str | None = None
    oidc_token: str | None = None
    simulation_mode: bool | None = None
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

    @classmethod
    def from_profile_config(cls, profile: ProfileConfig) -> ProfileResolutionSpec:
        """Build a :class:`ProfileResolutionSpec` from a canonical :class:`ProfileConfig`."""
        return cls(
            name=profile.name,
            base_url=profile.base_url,
            api_key=profile.api_key,
            security_key=profile.security_key,
            oidc_token=profile.oidc_token,
            simulation_mode=profile.simulation_mode,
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


@dataclass(frozen=True)
class ProfileResolutionOptions:
    """Caller-supplied overrides, stores, and precedence rules for profile resolution."""

    read_credential_source: Callable[[CredentialSource | None], Credentials]
    explicit_api_key: str | None = None
    explicit_security_key: str | None = None
    explicit_oidc_token: str | None = None
    explicit_base_url: str | None = None
    explicit_simulation_mode: bool | None = None
    explicit_oidc_verification: OIDCVerificationConfig | None = None
    credential_source: CredentialSource | None = None
    persistent_store_loader: Callable[[], CredentialSource | None] | None = None
    fallback_dotenv: Mapping[str, str] | None = None
    allow_cwd_dotenv: bool = False
    env_precedence: EnvPrecedence = "shell_first"


@dataclass(frozen=True)
class ResolvedProfileAuth:
    """Result of resolving credentials, ``base_url``, OIDC verification, and simulation mode."""

    api_key: str | None = None
    security_key: str | None = None
    oidc_token: str | None = None
    source: ResolvedCredentialSource = "none"
    normalized_auth_mode: NormalizedAuthMode | None = None
    effective_simulation: bool = False
    base_url: str | None = None
    oidc_verification: OIDCVerificationConfig | None = None


def resolve_profile_oidc_verification(
    spec: ProfileResolutionSpec,
    *,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str] | None = None,
    auth_mode: NormalizedAuthMode | None = None,
    simulation_mode: bool = False,
) -> OIDCVerificationConfig | None:
    """Resolve ``OIDCVerificationConfig`` strictly from *spec* and its ``env_file``.

    Returns ``None`` when *simulation_mode* is active or *auth_mode* is ``"api_key"``.
    Never falls back to ambient ``IMEDNET_OIDC_*`` shell or CWD ``.env`` variables.
    """
    from imednet.config import OIDCVerificationConfig

    if simulation_mode or auth_mode == "api_key":
        return None

    fallback = fallback_dotenv or {}
    oidc_issuer = clean_optional_str(spec.oidc_issuer) or clean_optional_str(
        env_file_values.get("IMEDNET_OIDC_ISSUER")
    )
    oidc_audience = clean_optional_str(spec.oidc_audience) or clean_optional_str(
        env_file_values.get("IMEDNET_OIDC_AUDIENCE")
    )
    oidc_jwks_url = clean_optional_str(spec.oidc_jwks_url) or clean_optional_str(
        env_file_values.get("IMEDNET_OIDC_JWKS_URL")
    )
    env_file_algos_raw = env_file_values.get("IMEDNET_OIDC_ALGORITHMS")
    oidc_algorithms: tuple[str, ...] | None = spec.oidc_algorithms
    if oidc_algorithms is None and env_file_algos_raw and env_file_algos_raw.strip():
        parsed_algos = tuple(item.strip() for item in env_file_algos_raw.split(",") if item.strip())
        oidc_algorithms = parsed_algos or None

    if spec.oidc_public_key_env:
        oidc_public_key = _lookup_profile_raw_value(
            spec.oidc_public_key_env,
            env_file_values=env_file_values,
            fallback_dotenv=fallback,
            allow_ambient_env=True,
        )
    else:
        oidc_public_key = _lookup_profile_raw_value(
            "IMEDNET_OIDC_PUBLIC_KEY",
            env_file_values=env_file_values,
            fallback_dotenv=fallback,
            allow_ambient_env=False,
        )

    oidc_leeway: float | None = (
        _clean_optional_float(
            {"oidc_leeway": spec.oidc_leeway},
            "oidc_leeway",
            context=f"Profile {spec.name!r}",
            allow_zero=True,
        )
        if spec.oidc_leeway is not None
        else parse_oidc_leeway_str(
            env_file_values.get("IMEDNET_OIDC_LEEWAY"),
            profile_name=spec.name,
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


def _resolve_effective_simulation(
    spec: ProfileResolutionSpec,
    options: ProfileResolutionOptions,
    normalized_mode: NormalizedAuthMode | None,
) -> bool:
    """Resolve effective simulation mode from explicit override, shell env, profile, and mode."""
    if options.explicit_simulation_mode is not None:
        return bool(options.explicit_simulation_mode)
    if options.env_precedence == "shell_first" and (
        (env_sim_raw := os.getenv("IMEDNET_SIMULATION_MODE")) is not None
    ):
        return parse_bool(env_sim_raw, strict=False)
    if spec.simulation_mode is not None:
        return bool(spec.simulation_mode)
    return normalized_mode == "sim"


def _resolve_env_tier_credentials(
    spec: ProfileResolutionSpec,
    *,
    normalized_mode: NormalizedAuthMode | None,
    env_file_values: Mapping[str, str],
    env_precedence: EnvPrecedence,
) -> tuple[str | None, str | None, str | None, ResolvedCredentialSource] | None:
    """Resolve credentials from ``env_file`` and ``os.environ`` respecting *env_precedence*."""
    api_key_var = spec.api_key_env or "IMEDNET_API_KEY"
    security_key_var = spec.security_key_env or "IMEDNET_SECURITY_KEY"
    oidc_var = spec.oidc_token_env or "IMEDNET_OIDC_TOKEN"

    if env_precedence == "env_file_first":
        tiers: list[
            tuple[Mapping[str, str], str | None, str | None, str | None, ResolvedCredentialSource]
        ] = []
        if spec.env_file:
            tiers.append((env_file_values, api_key_var, security_key_var, oidc_var, "profile"))
        tiers.append((os.environ, api_key_var, security_key_var, oidc_var, "environment"))
    else:
        # CLI/SDK: shell IMEDNET_* -> profile env_file -> profile custom *_env in os.environ
        tiers = [
            (
                os.environ,
                "IMEDNET_API_KEY",
                "IMEDNET_SECURITY_KEY",
                "IMEDNET_OIDC_TOKEN",
                "environment",
            ),
        ]
        if spec.env_file:
            tiers.append((env_file_values, api_key_var, security_key_var, oidc_var, "profile"))
        if spec.api_key_env or spec.security_key_env or spec.oidc_token_env:
            tiers.append(
                (
                    os.environ,
                    spec.api_key_env,
                    spec.security_key_env,
                    spec.oidc_token_env,
                    "profile",
                )
            )

    for mapping, a_var, s_var, o_var, source_label in tiers:
        creds = lookup_mapping_credentials(
            mapping,
            api_key_var=a_var,
            security_key_var=s_var,
            oidc_var=o_var,
            auth_mode=normalized_mode,
        )
        if any(creds):
            return (*creds, source_label)
    return None


def _read_filtered_source_credentials(
    source: CredentialSource,
    options: ProfileResolutionOptions,
    *,
    normalized_mode: NormalizedAuthMode | None,
) -> tuple[str | None, str | None, str | None]:
    snapshot = options.read_credential_source(source)
    return filter_credentials_for_auth_mode(
        snapshot.api_key,
        snapshot.security_key,
        snapshot.oidc_token,
        auth_mode=normalized_mode,
    )


def _resolve_fallback_credentials(
    spec: ProfileResolutionSpec,
    options: ProfileResolutionOptions,
    *,
    normalized_mode: NormalizedAuthMode | None,
    fallback_dotenv: Mapping[str, str],
) -> tuple[str | None, str | None, str | None, ResolvedCredentialSource]:
    inline_creds = filter_credentials_for_auth_mode(
        spec.api_key,
        spec.security_key,
        spec.oidc_token,
        auth_mode=normalized_mode,
    )
    if any(inline_creds):
        return (*inline_creds, "profile")

    persistent_store = (
        options.persistent_store_loader() if options.persistent_store_loader is not None else None
    )
    if persistent_store is not None:
        store_creds = _read_filtered_source_credentials(
            persistent_store,
            options,
            normalized_mode=normalized_mode,
        )
        if any(store_creds):
            return (*store_creds, "store")

    if options.allow_cwd_dotenv and fallback_dotenv:
        dotenv_creds = lookup_mapping_credentials(
            fallback_dotenv,
            api_key_var=spec.api_key_env or "IMEDNET_API_KEY",
            security_key_var=spec.security_key_env or "IMEDNET_SECURITY_KEY",
            oidc_var=spec.oidc_token_env or "IMEDNET_OIDC_TOKEN",
            auth_mode=normalized_mode,
        )
        if any(dotenv_creds):
            return (*dotenv_creds, "dotenv")

    return None, None, None, "none"


def _resolve_credentials_for_spec(
    spec: ProfileResolutionSpec,
    options: ProfileResolutionOptions,
    *,
    normalized_mode: NormalizedAuthMode | None,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
) -> tuple[str | None, str | None, str | None, ResolvedCredentialSource]:
    """Resolve credentials across strictly isolated tiers without partial-key mixing."""
    if (
        options.explicit_api_key is not None
        or options.explicit_security_key is not None
        or options.explicit_oidc_token is not None
    ):
        return (
            options.explicit_api_key,
            options.explicit_security_key,
            options.explicit_oidc_token,
            "explicit",
        )

    if options.credential_source is not None:
        src_creds = _read_filtered_source_credentials(
            options.credential_source,
            options,
            normalized_mode=normalized_mode,
        )
        if any(src_creds):
            return (*src_creds, "credential_source")

    env_result = _resolve_env_tier_credentials(
        spec,
        normalized_mode=normalized_mode,
        env_file_values=env_file_values,
        env_precedence=options.env_precedence,
    )
    if env_result is not None:
        return env_result

    return _resolve_fallback_credentials(
        spec,
        options,
        normalized_mode=normalized_mode,
        fallback_dotenv=fallback_dotenv,
    )


def _resolve_base_url(
    spec: ProfileResolutionSpec,
    options: ProfileResolutionOptions,
    *,
    env_file_values: Mapping[str, str],
    fallback_dotenv: Mapping[str, str],
) -> str | None:
    """Resolve ``base_url`` according to *options.env_precedence*."""
    if options.explicit_base_url is not None:
        return options.explicit_base_url
    candidates: tuple[str | None, ...]
    if options.env_precedence == "shell_first":
        candidates = (
            os.getenv("IMEDNET_BASE_URL"),
            spec.base_url,
            env_file_values.get("IMEDNET_BASE_URL"),
        )
    else:
        candidates = (
            spec.base_url,
            env_file_values.get("IMEDNET_BASE_URL"),
            os.getenv("IMEDNET_BASE_URL"),
            fallback_dotenv.get("IMEDNET_BASE_URL") if options.allow_cwd_dotenv else None,
        )
    for candidate in candidates:
        cleaned = clean_optional_str(candidate)
        if cleaned is not None:
            return cleaned
    return None


def resolve_profile_auth(
    spec: ProfileResolutionSpec,
    options: ProfileResolutionOptions,
) -> ResolvedProfileAuth:
    """Resolve credentials, ``base_url``, OIDC verification, and simulation mode for *spec*.

    Precedence of ``env_file`` versus ambient ``os.environ`` is controlled by
    ``options.env_precedence``:

    - ``"shell_first"`` (used by :func:`imednet.config.load_config` and ``imednet auth status``):
      explicit args > ``credential_source`` > shell ``IMEDNET_*`` > profile ``env_file`` >
      profile custom ``*_env`` in ``os.environ`` > legacy inline profile secrets >
      persistent ``CredentialStore``.
    - ``"env_file_first"`` (used by TUI :func:`imednet.cli.utils.profiles.resolve_profile_config`):
      ``credential_source`` > profile ``env_file`` > ``os.environ`` (via profile ``*_env`` or
      ``IMEDNET_*``) > legacy inline profile secrets > persistent ``CredentialStore`` >
      CWD ``.env`` (synthetic unscoped ``default`` profile only).
    """
    normalized_mode = normalize_auth_mode(spec.auth_mode)
    effective_sim = _resolve_effective_simulation(spec, options, normalized_mode)

    if effective_sim:
        sim_base_url = _resolve_base_url(
            spec,
            options,
            env_file_values={},
            fallback_dotenv={},
        )
        has_explicit = any(
            val is not None
            for val in (
                options.explicit_api_key,
                options.explicit_security_key,
                options.explicit_oidc_token,
            )
        )
        return ResolvedProfileAuth(
            api_key=options.explicit_api_key,
            security_key=options.explicit_security_key,
            oidc_token=options.explicit_oidc_token,
            source="explicit" if has_explicit else "none",
            normalized_auth_mode=normalized_mode,
            effective_simulation=True,
            base_url=sim_base_url,
            oidc_verification=options.explicit_oidc_verification,
        )

    env_file_values = (
        load_profile_env_file(spec.env_file, profile_name=spec.name) if spec.env_file else {}
    )
    dotenv_map = (
        options.fallback_dotenv if (options.allow_cwd_dotenv and options.fallback_dotenv) else {}
    )

    api_key, security_key, oidc_token, source = _resolve_credentials_for_spec(
        spec,
        options,
        normalized_mode=normalized_mode,
        env_file_values=env_file_values,
        fallback_dotenv=dotenv_map,
    )
    resolved_base_url = _resolve_base_url(
        spec,
        options,
        env_file_values=env_file_values,
        fallback_dotenv=dotenv_map,
    )
    resolved_oidc_verification = (
        options.explicit_oidc_verification
        if options.explicit_oidc_verification is not None
        else resolve_profile_oidc_verification(
            spec,
            env_file_values=env_file_values,
            fallback_dotenv=dotenv_map,
            auth_mode=normalized_mode,
            simulation_mode=False,
        )
    )

    return ResolvedProfileAuth(
        api_key=api_key,
        security_key=security_key,
        oidc_token=oidc_token,
        source=source,
        normalized_auth_mode=normalized_mode,
        effective_simulation=False,
        base_url=resolved_base_url,
        oidc_verification=resolved_oidc_verification,
    )
