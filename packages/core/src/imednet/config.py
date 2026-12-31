"""Global SDK configuration state.

This module provides the core configuration object for the iMednet SDK.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from imednet.auth.credentials import Credentials, CredentialSource
from imednet.errors.base import DiagnosticContext
from imednet.errors.hints import resolve_config_recovery_hint
from imednet.errors.validation import ConfigurationError
from imednet.profiles import (
    PROFILE_ENV,
    ProfileConfig,
    load_config_registry,
    resolve_profile_aware_study_key,
)
from imednet.utils.validators import parse_bool

__all__ = [
    "Config",
    "OIDCVerificationConfig",
    "ResultResolutionPolicy",
    "dotenv_fallback_context",
    "get_dotenv_context",
    "load_config",
    "parse_result_resolution_policy",
    "should_resolve_results",
]

_EMPTY_DOTENV: Mapping[str, str] = MappingProxyType({})
_DOTENV_FALLBACK_CTX: ContextVar[Mapping[str, str]] = ContextVar(
    "imednet_dotenv_fallback",
    default=_EMPTY_DOTENV,
)


def get_dotenv_context() -> Mapping[str, str]:
    """Return the read-only scoped ``.env`` fallback mapping for the active context."""
    return _DOTENV_FALLBACK_CTX.get()


@contextmanager
def dotenv_fallback_context(values: Mapping[str, str] | None) -> Iterator[None]:
    """Bind parsed ``.env`` key/value pairs as a scoped fallback tier without mutating ``os.environ``."""
    scoped: Mapping[str, str] = (
        MappingProxyType(
            {
                key: value
                for key, value in values.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        )
        if values
        else _EMPTY_DOTENV
    )
    token = _DOTENV_FALLBACK_CTX.set(scoped)
    try:
        yield
    finally:
        _DOTENV_FALLBACK_CTX.reset(token)


class ResultResolutionPolicy(StrEnum):
    """Policy controlling automatic ``resultUrl`` verification for terminal jobs."""

    ALWAYS = "always"
    IF_RESULT_URL = "if_result_url"
    NEVER = "never"


def parse_result_resolution_policy(
    value: ResultResolutionPolicy | str | None,
    *,
    default: ResultResolutionPolicy = ResultResolutionPolicy.IF_RESULT_URL,
) -> ResultResolutionPolicy:
    """Parse a :class:`ResultResolutionPolicy` from an enum member or string."""
    if value is None:
        return default
    if isinstance(value, ResultResolutionPolicy):
        return value
    if not isinstance(value, str):
        raise ConfigurationError(
            "Invalid result_resolution_policy: expected ResultResolutionPolicy or string, "
            f"got {type(value).__name__}"
        )
    normalized = value.strip().lower().replace("-", "_")
    if not normalized:
        return default
    try:
        return ResultResolutionPolicy(normalized)
    except ValueError:
        allowed = ", ".join(member.value for member in ResultResolutionPolicy)
        raise ConfigurationError(
            f"Invalid result_resolution_policy {value!r}; expected one of: {allowed}"
        ) from None


def should_resolve_results(
    policy: ResultResolutionPolicy,
    override: bool | None = None,
) -> bool:
    """Return whether ``resultUrl`` should be fetched for *policy* and optional *override*."""
    if override is not None:
        return bool(override)
    return policy is not ResultResolutionPolicy.NEVER


def _normalize_optional_str(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_algorithms(
    value: str | tuple[str, ...] | list[str] | None,
) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        parsed = tuple(item.strip() for item in value.split(",") if item.strip())
        return parsed or None
    parsed = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    return parsed or None


def _normalize_audience(
    value: str | tuple[str, ...] | list[str] | None,
) -> str | tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    parsed = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    return parsed or None


@dataclass(frozen=True)
class OIDCVerificationConfig:
    """Immutable OIDC JWT verification configuration.

    Attributes:
        issuer: Expected JWT ``iss`` claim.
        audience: Expected JWT ``aud`` claim or allowlist of audiences.
        jwks_url: HTTPS JWKS endpoint URL used to fetch verification keys.
        public_key: Cryptographic public key (PEM/SSH/JWK/key object) or symmetric secret.
        algorithms: Allowed JWS signing algorithms.
        leeway: Clock skew leeway in seconds for temporal claims.
    """

    issuer: str | None = None
    audience: str | tuple[str, ...] | list[str] | None = None
    jwks_url: str | None = None
    public_key: str | bytes | Any | None = None
    algorithms: tuple[str, ...] | list[str] | None = None
    leeway: float = 0.0

    def __post_init__(self) -> None:
        """Normalize optional string and sequence fields into immutable values."""
        object.__setattr__(self, "issuer", _normalize_optional_str(self.issuer))
        object.__setattr__(self, "audience", _normalize_audience(self.audience))
        object.__setattr__(self, "jwks_url", _normalize_optional_str(self.jwks_url))
        if isinstance(self.public_key, str) and not self.public_key.strip():
            object.__setattr__(self, "public_key", None)
        object.__setattr__(self, "algorithms", _normalize_algorithms(self.algorithms))
        if isinstance(self.leeway, int) and not isinstance(self.leeway, bool):
            object.__setattr__(self, "leeway", float(self.leeway))

    def __repr__(self) -> str:
        """Return a redacted representation masking ``public_key``."""
        masked_key = "'********'" if self.public_key is not None else "None"
        return (
            f"OIDCVerificationConfig(issuer={self.issuer!r}, audience={self.audience!r}, "
            f"jwks_url={self.jwks_url!r}, public_key={masked_key}, "
            f"algorithms={self.algorithms!r}, leeway={self.leeway!r})"
        )

    @classmethod
    def _from_mapping(cls, source: Mapping[str, str]) -> OIDCVerificationConfig | None:
        raw_public_key = source.get("IMEDNET_OIDC_PUBLIC_KEY")
        public_key = (
            raw_public_key if isinstance(raw_public_key, str) and raw_public_key.strip() else None
        )
        jwks_url = _normalize_optional_str(source.get("IMEDNET_OIDC_JWKS_URL"))
        audience = _normalize_optional_str(source.get("IMEDNET_OIDC_AUDIENCE"))
        algorithms = _normalize_algorithms(source.get("IMEDNET_OIDC_ALGORITHMS"))
        issuer = _normalize_optional_str(source.get("IMEDNET_OIDC_ISSUER"))

        if all(value is None for value in (public_key, jwks_url, audience, algorithms, issuer)):
            return None

        return cls(
            issuer=issuer,
            audience=audience,
            jwks_url=jwks_url,
            public_key=public_key,
            algorithms=algorithms,
        )

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
    ) -> OIDCVerificationConfig | None:
        """Parse ``IMEDNET_OIDC_*`` verification settings from *env* (default ``os.environ``).

        When *env* is ``None``, real shell ``os.environ`` variables are inspected first and the
        scoped ``.env`` fallback context is consulted only when no ``IMEDNET_OIDC_*`` settings are
        present in ``os.environ``. Returns ``None`` when no OIDC verification variables are
        configured.
        """
        if env is not None:
            return cls._from_mapping(env)
        from_shell = cls._from_mapping(os.environ)
        if from_shell is not None:
            return from_shell
        dotenv_values = get_dotenv_context()
        if dotenv_values:
            return cls._from_mapping(dotenv_values)
        return None


@dataclass(frozen=True)
class Config:
    """Configuration object for the SDK client.

    Attributes:
        api_key: The API key for authentication.
        security_key: The security key for authentication.
        base_url: The base URL for the iMednet API.
        oidc_token: Optional OIDC token for authentication.
        timeout: The default timeout for network requests.
        strict_mode: Toggle strict mode for data validation.
        simulation_mode: Toggle offline simulation mode.
        result_resolution_policy: Policy for resolving terminal job ``resultUrl`` payloads.
        oidc_verification: Optional immutable OIDC token verification settings.
        profile: Optional active profile name resolved from ``config.toml``.
        default_study_key: Optional default study key for study-scoped endpoints.
        credential_source: Optional caller-owned credential source retained for token refresh.
    """

    api_key: str | None = None
    security_key: str | None = None
    base_url: str | None = None
    oidc_token: str | None = None
    timeout: float = 30.0
    strict_mode: bool = False
    simulation_mode: bool = False
    result_resolution_policy: ResultResolutionPolicy = ResultResolutionPolicy.IF_RESULT_URL
    oidc_verification: OIDCVerificationConfig | None = None
    profile: str | None = None
    default_study_key: str | None = None
    credential_source: CredentialSource | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        """Return a string representation of the configuration.

        Security-sensitive fields are masked.

        Returns:
            A string representation of the configuration.
        """
        masked_source = "'********'" if self.credential_source is not None else "None"
        return (
            "Config(api_key='********', security_key='********', oidc_token='********', "
            f"base_url={self.base_url!r}, timeout={self.timeout!r}, "
            f"strict_mode={self.strict_mode!r}, simulation_mode={self.simulation_mode!r}, "
            f"result_resolution_policy={self.result_resolution_policy!r}, "
            f"oidc_verification={self.oidc_verification!r}, "
            f"profile={self.profile!r}, default_study_key={self.default_study_key!r}, "
            f"credential_source={masked_source})"
        )


def _read_credential_source(credential_source: CredentialSource | None) -> Credentials:
    """Read and validate a snapshot from an optional CredentialSource."""
    from imednet.auth.stores import VaultLockedError

    credentials = Credentials()
    if credential_source is not None:
        try:
            snapshot = credential_source.get_credentials()
            if snapshot is not None:
                credentials = snapshot
        except VaultLockedError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "Credential source lookup failed",
                diagnostic_context=DiagnosticContext(cause_type=type(exc).__name__),
            ) from None
        if not isinstance(credentials, Credentials):
            raise ConfigurationError("Credential source returned an invalid snapshot")
    return credentials


def _finalize_credentials(
    api_key: str | None,
    security_key: str | None,
    base_url: str | None,
    oidc_token: str | None,
    *,
    simulation_mode: bool,
    require_credentials: bool,
    has_transport: bool = False,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Normalize string fields and validate authentication requirements."""
    api_key = (api_key or "").strip() or None
    security_key = (security_key or "").strip() or None
    base_url = base_url.strip() if base_url else None
    oidc_token = (oidc_token or "").strip() or None

    if simulation_mode:
        api_key = api_key or "simulated_api_key"
        security_key = security_key or "simulated_security_key"
    elif require_credentials and not has_transport and not oidc_token:
        if not api_key and not security_key:
            raise ConfigurationError(
                "Either OIDC token or both API key and security key are required",
                hint=resolve_config_recovery_hint("both"),
            )
        if not api_key:
            raise ConfigurationError(
                "API key is required when not using OIDC",
                hint=resolve_config_recovery_hint("api_key"),
            )
        if not security_key:
            raise ConfigurationError(
                "Security key is required when not using OIDC",
                hint=resolve_config_recovery_hint("security_key"),
            )
    return api_key, security_key, base_url, oidc_token


def merge_config_overrides(
    config: Config,
    *,
    api_key: str | None = None,
    security_key: str | None = None,
    base_url: str | None = None,
    oidc_token: str | None = None,
    timeout: float | None = None,
    strict_mode: bool | None = None,
    simulation_mode: bool | None = None,
    result_resolution_policy: ResultResolutionPolicy | str | None = None,
    oidc_verification: OIDCVerificationConfig | None = None,
    profile: str | None = None,
    default_study_key: str | None = None,
    credential_source: CredentialSource | None = None,
    require_credentials: bool = True,
    has_transport: bool = False,
) -> Config:
    """Apply explicit overrides onto a pre-resolved Config without reading environment variables."""
    credentials = _read_credential_source(credential_source)
    resolved_api_key = (
        api_key
        if api_key is not None
        else (credentials.api_key if credentials.api_key is not None else config.api_key)
    )
    resolved_security_key = (
        security_key
        if security_key is not None
        else (
            credentials.security_key
            if credentials.security_key is not None
            else config.security_key
        )
    )
    resolved_oidc_token = (
        oidc_token
        if oidc_token is not None
        else (credentials.oidc_token if credentials.oidc_token is not None else config.oidc_token)
    )
    resolved_base_url = base_url if base_url is not None else config.base_url
    resolved_timeout = timeout if timeout is not None else config.timeout
    resolved_strict_mode = strict_mode if strict_mode is not None else config.strict_mode
    resolved_simulation_mode = (
        simulation_mode if simulation_mode is not None else config.simulation_mode
    )
    resolved_result_policy = (
        parse_result_resolution_policy(result_resolution_policy)
        if result_resolution_policy is not None
        else config.result_resolution_policy
    )
    resolved_oidc_verification = (
        oidc_verification if oidc_verification is not None else config.oidc_verification
    )
    resolved_profile = _normalize_optional_str(profile) if profile is not None else config.profile
    resolved_default_study = (
        _normalize_optional_str(default_study_key)
        if default_study_key is not None
        else config.default_study_key
    )
    resolved_credential_source = (
        credential_source if credential_source is not None else config.credential_source
    )

    resolved_api_key, resolved_security_key, resolved_base_url, resolved_oidc_token = (
        _finalize_credentials(
            resolved_api_key,
            resolved_security_key,
            resolved_base_url,
            resolved_oidc_token,
            simulation_mode=resolved_simulation_mode,
            require_credentials=require_credentials,
            has_transport=has_transport,
        )
    )
    updated = replace(
        config,
        api_key=resolved_api_key,
        security_key=resolved_security_key,
        base_url=resolved_base_url,
        oidc_token=resolved_oidc_token,
        timeout=resolved_timeout,
        strict_mode=resolved_strict_mode,
        simulation_mode=resolved_simulation_mode,
        result_resolution_policy=resolved_result_policy,
        oidc_verification=resolved_oidc_verification,
        profile=resolved_profile,
        default_study_key=resolved_default_study,
        credential_source=resolved_credential_source,
    )
    return config if updated == config else updated


def _resolve_persistent_store(
    profile: str | None = None,
    *,
    unlock_session: Any | None = None,
) -> CredentialSource | None:
    """Resolve the persistent credential store scoped to *profile* if configured or available."""
    from imednet.auth.stores import resolve_credential_store

    return resolve_credential_store(profile=profile, unlock_session=unlock_session)


def _resolve_profile_oidc_verification(profile: ProfileConfig) -> OIDCVerificationConfig | None:
    """Build ``OIDCVerificationConfig`` strictly from *profile* without ambient env fallback."""
    from imednet._profile_resolution import (
        ProfileResolutionSpec,
        normalize_auth_mode,
        resolve_profile_oidc_verification,
    )

    return resolve_profile_oidc_verification(
        ProfileResolutionSpec.from_profile_config(profile),
        env_file_values={},
        auth_mode=normalize_auth_mode(profile.auth_mode),
        simulation_mode=bool(profile.simulation_mode),
    )


def load_config(
    api_key: str | None = None,
    security_key: str | None = None,
    base_url: str | None = None,
    oidc_token: str | None = None,
    timeout: float | None = None,
    strict_mode: bool | None = None,
    simulation_mode: bool | None = None,
    *,
    result_resolution_policy: ResultResolutionPolicy | str | None = None,
    oidc_verification: OIDCVerificationConfig | None = None,
    profile: str | None = None,
    default_study_key: str | None = None,
    config_file: str | Path | None = None,
    credential_source: CredentialSource | None = None,
    require_credentials: bool = True,
    has_transport: bool = False,
) -> Config:
    """Return configuration using deterministic precedence across args, env, profiles, and stores.

    Precedence order (highest to lowest):

    1. Explicit arguments passed to :func:`load_config`.
    2. Caller-owned ``credential_source`` (for credentials).
    3. Real shell ``IMEDNET_*`` environment variables (including ``IMEDNET_PROFILE`` and ``IMEDNET_STUDY_KEY``).
    4. Selected profile from ``~/.imednet/config.toml`` (including ``env_file``, custom ``*_env``
       references, ``auth_mode``, and legacy inline credentials; ``auth_mode`` filters credentials
       across shell, profile, and persistent store tiers without mutating ``os.environ``).
    5. Persistent :class:`~imednet.auth.CredentialStore` (OS keyring or encrypted vault).
    6. Scoped ``.env`` fallback context (ignored for credentials, ``base_url``, and OIDC
       verification whenever a named profile is selected, including explicit ``[profiles.default]``).
    7. Built-in defaults.

    Note:
        Unlike TUI :func:`imednet.cli.utils.profiles.resolve_profile_config` (which prioritizes a
        profile's ``env_file`` over ambient ``os.environ`` so interactive profile switching stays
        isolated from shell keys), :func:`load_config` preserves real shell ``IMEDNET_*`` overrides
        above profile ``env_file`` and custom ``*_env`` settings.

    Args:
        api_key: The API key for authentication. Defaults to IMEDNET_API_KEY environment variable.
        security_key: The security key for authentication. Defaults to IMEDNET_SECURITY_KEY environment variable.
        base_url: The base URL for the iMednet API. Defaults to IMEDNET_BASE_URL environment variable.
        oidc_token: Optional OIDC token. Defaults to IMEDNET_OIDC_TOKEN environment variable.
        timeout: HTTP request timeout in seconds. Defaults to IMEDNET_TIMEOUT environment variable or 30.0.
        strict_mode: Toggle strict mode for data validation. Defaults to IMEDNET_STRICT_MODE environment variable or False.
        simulation_mode: Toggle offline simulation mode. Defaults to IMEDNET_SIMULATION_MODE environment variable or False.
        result_resolution_policy: Policy governing automatic terminal ``resultUrl`` verification.
            Defaults to IMEDNET_RESULT_RESOLUTION_POLICY environment variable or ``if_result_url``.
        oidc_verification: Optional immutable OIDC token verification configuration. When omitted,
            named profiles resolve OIDC verification strictly from the selected profile and its
            ``env_file`` (skipped when ``auth_mode`` is ``api-key``) without falling back to
            ambient ``IMEDNET_OIDC_*`` environment variables; unprofiled loads fall back to
            ``OIDCVerificationConfig.from_env()``.
        profile: Optional named profile from ``config.toml`` (overrides ``IMEDNET_PROFILE`` and ``active_profile``).
        default_study_key: Optional default study key (overrides ``IMEDNET_STUDY_KEY`` and profile ``study_key``).
        config_file: Optional explicit path to ``config.toml``.
        credential_source: Optional caller-owned source, consulted before the environment.
        require_credentials: Validate default credential requirements. Custom authentication
            or an injected client owns authentication when this is False.
        has_transport: Bypass default credential requirements when an offline HTTP transport
            is supplied.

    Returns:
        The loaded SDK configuration.

    Raises:
        ConfigurationError: If required authentication parameters are missing, a requested profile
            is undefined, a configured ``env_file`` is missing or unreadable, or credential loading fails.
    """
    from imednet._profile_resolution import (
        ProfileResolutionOptions,
        ProfileResolutionSpec,
        resolve_profile_auth,
    )

    dotenv_values = get_dotenv_context()

    requested_profile = _normalize_optional_str(profile) or _normalize_optional_str(
        os.getenv(PROFILE_ENV)
    )
    registry = load_config_registry(config_file)
    if requested_profile is None and registry.active_profile is None:
        requested_profile = _normalize_optional_str(dotenv_values.get(PROFILE_ENV))
    resolved_profile_name: str | None = None
    selected_profile: ProfileConfig | None = None
    if requested_profile is not None or registry.active_profile is not None:
        resolved_profile_name, selected_profile = registry.resolve_profile(requested_profile)

    resolved_oidc_verification: OIDCVerificationConfig | None
    resolved_auth_mode: str | None = None
    if selected_profile is not None:
        resolved_auth = resolve_profile_auth(
            ProfileResolutionSpec.from_profile_config(selected_profile),
            ProfileResolutionOptions(
                explicit_api_key=api_key,
                explicit_security_key=security_key,
                explicit_oidc_token=oidc_token,
                explicit_base_url=base_url,
                explicit_simulation_mode=simulation_mode,
                explicit_oidc_verification=oidc_verification,
                credential_source=credential_source,
                read_credential_source=_read_credential_source,
                persistent_store_loader=(
                    (lambda: _resolve_persistent_store(profile=resolved_profile_name))
                    if (require_credentials and not has_transport)
                    else None
                ),
                allow_cwd_dotenv=False,
                env_precedence="shell_first",
            ),
        )
        api_key = resolved_auth.api_key
        security_key = resolved_auth.security_key
        oidc_token = resolved_auth.oidc_token
        base_url = resolved_auth.base_url
        simulation_mode = resolved_auth.effective_simulation
        resolved_oidc_verification = resolved_auth.oidc_verification
        resolved_auth_mode = resolved_auth.normalized_auth_mode
    else:
        credentials = _read_credential_source(credential_source)

        # Tiers 1-3: explicit arguments -> credential_source -> real shell IMEDNET_* env vars
        api_key = api_key if api_key is not None else credentials.api_key
        security_key = security_key if security_key is not None else credentials.security_key
        oidc_token = oidc_token if oidc_token is not None else credentials.oidc_token
        api_key = api_key if api_key is not None else os.getenv("IMEDNET_API_KEY")
        security_key = (
            security_key if security_key is not None else os.getenv("IMEDNET_SECURITY_KEY")
        )
        oidc_token = oidc_token if oidc_token is not None else os.getenv("IMEDNET_OIDC_TOKEN")

        base_url = base_url if base_url is not None else os.getenv("IMEDNET_BASE_URL")
        if base_url is None:
            base_url = dotenv_values.get("IMEDNET_BASE_URL")

        if simulation_mode is None:
            env_simulation_mode = os.getenv("IMEDNET_SIMULATION_MODE")
            if env_simulation_mode is not None:
                simulation_mode = parse_bool(env_simulation_mode, strict=False)

        # Tier 5: persistent CredentialStore (consulted before scoped .env fallback)
        if (
            require_credentials
            and not simulation_mode
            and not has_transport
            and oidc_token is None
            and api_key is None
            and security_key is None
        ):
            persistent_store = _resolve_persistent_store(profile=None)
            if persistent_store is not None:
                stored = _read_credential_source(persistent_store)
                api_key = stored.api_key
                security_key = stored.security_key
                oidc_token = stored.oidc_token

        # Tier 6: scoped .env fallback (unprofiled only)
        has_resolved_credentials = (
            oidc_token is not None or api_key is not None or security_key is not None
        )
        if not has_resolved_credentials:
            if simulation_mode is None:
                dotenv_simulation_mode = dotenv_values.get("IMEDNET_SIMULATION_MODE")
                if dotenv_simulation_mode is not None:
                    simulation_mode = parse_bool(dotenv_simulation_mode, strict=False)
            api_key = dotenv_values.get("IMEDNET_API_KEY")
            security_key = dotenv_values.get("IMEDNET_SECURITY_KEY")
            oidc_token = dotenv_values.get("IMEDNET_OIDC_TOKEN")

        if simulation_mode is None:
            simulation_mode = False

        resolved_oidc_verification = (
            oidc_verification
            if oidc_verification is not None
            else OIDCVerificationConfig.from_env()
        )

    env_timeout_str = os.getenv("IMEDNET_TIMEOUT")
    if timeout is None and env_timeout_str is not None:
        try:
            timeout = float(env_timeout_str)
        except (ValueError, TypeError):
            timeout = 30.0
    if timeout is None and selected_profile is not None and selected_profile.timeout is not None:
        timeout = selected_profile.timeout
    if timeout is None:
        dotenv_timeout_str = dotenv_values.get("IMEDNET_TIMEOUT")
        if dotenv_timeout_str is not None:
            try:
                timeout = float(dotenv_timeout_str)
            except (ValueError, TypeError):
                timeout = 30.0
    if timeout is None:
        timeout = 30.0

    if strict_mode is None:
        env_strict_mode = os.getenv("IMEDNET_STRICT_MODE")
        if env_strict_mode is not None:
            strict_mode = parse_bool(env_strict_mode, strict=False)
        elif selected_profile is not None and selected_profile.strict_mode is not None:
            strict_mode = selected_profile.strict_mode
        elif (dotenv_strict_mode := dotenv_values.get("IMEDNET_STRICT_MODE")) is not None:
            strict_mode = parse_bool(dotenv_strict_mode, strict=False)
        else:
            strict_mode = False

    raw_policy: ResultResolutionPolicy | str | None = result_resolution_policy
    if raw_policy is None:
        raw_policy = os.getenv("IMEDNET_RESULT_RESOLUTION_POLICY")
    if raw_policy is None and selected_profile is not None:
        raw_policy = selected_profile.result_resolution_policy
    if raw_policy is None:
        raw_policy = dotenv_values.get("IMEDNET_RESULT_RESOLUTION_POLICY")
    resolved_result_policy = parse_result_resolution_policy(raw_policy)

    resolved_study_key = (
        _normalize_optional_str(default_study_key)
        or _normalize_optional_str(os.getenv("IMEDNET_STUDY_KEY"))
        or resolve_profile_aware_study_key(
            profile=resolved_profile_name,
            registry=registry,
            dotenv_values=dotenv_values,
        )
    )

    if (
        selected_profile is not None
        and resolved_auth_mode == "oidc"
        and require_credentials
        and not has_transport
        and not simulation_mode
        and not (oidc_token and oidc_token.strip())
    ):
        raise ConfigurationError(
            f"OIDC token is required for profile {selected_profile.name!r} (auth_mode='oidc')",
            hint=resolve_config_recovery_hint("both"),
        )

    api_key, security_key, base_url, oidc_token = _finalize_credentials(
        api_key,
        security_key,
        base_url,
        oidc_token,
        simulation_mode=simulation_mode,
        require_credentials=require_credentials,
        has_transport=has_transport,
    )

    return Config(
        api_key=api_key,
        security_key=security_key,
        base_url=base_url,
        oidc_token=oidc_token,
        timeout=timeout,
        strict_mode=strict_mode,
        simulation_mode=simulation_mode,
        result_resolution_policy=resolved_result_policy,
        oidc_verification=resolved_oidc_verification,
        profile=resolved_profile_name,
        default_study_key=resolved_study_key,
        credential_source=credential_source,
    )
