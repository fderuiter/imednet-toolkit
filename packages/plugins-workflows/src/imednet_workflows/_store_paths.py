"""Shared origin-scoped store path resolution, traversal checks, and POSIX hardening helpers."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from imednet.spi.utils import (
    PathTraversalValidationError,
    extract_sdk_profile,
    get_base_url_context,
    get_profile_context,
    get_study_context,
    normalize_cache_origin,
    resolve_ambient_profile_config,
    resolve_sdk_base_url,
    validate_partition_key,
)

from ._workflow_helpers import SIMULATION_ORIGIN_SEGMENT, is_simulation_mode_active

_ORIG_PATH_HOME_FUNC = getattr(Path.home, "__func__", Path.home)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_SAFE_SEGMENT_SUB_RE = re.compile(r"[^a-zA-Z0-9_.-]")


def resolve_dynamic_home() -> Path:
    """Resolve user home directory dynamically honoring monkeypatched ``Path.home()`` and ``HOME``."""
    home_fn = Path.home
    if getattr(home_fn, "__func__", home_fn) is not _ORIG_PATH_HOME_FUNC:
        return Path(home_fn())
    env_home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if env_home and env_home.strip():
        return Path(env_home.strip())
    return Path.home()


def expand_store_path(raw_path: str | Path) -> Path:
    """Expand leading ``~`` using dynamic home resolution."""
    raw_str = os.fspath(raw_path)
    if raw_str == "~":
        return resolve_dynamic_home()
    if raw_str.startswith(("~/", "~\\")):
        return resolve_dynamic_home() / raw_str[2:]
    return Path(raw_str).expanduser()


def _has_control_or_null(value: str) -> bool:
    """Return True if *value* contains NUL or ASCII control characters."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def sanitize_origin_segment(raw_url: str) -> str:
    """Normalize and validate an origin URL into a safe single directory segment."""
    candidate = raw_url.strip() if raw_url and raw_url.strip() else "http://localhost"
    decoded = unquote(candidate)
    if _has_control_or_null(candidate) or _has_control_or_null(decoded):
        raise PathTraversalValidationError("Origin URL must not contain control characters.")
    if "\\" in candidate or "\\" in decoded or _WINDOWS_DRIVE_RE.match(decoded):
        raise PathTraversalValidationError(f"Unsafe path delimiters in origin URL: {raw_url!r}")
    if candidate.startswith("/") or decoded.startswith("/"):
        raise PathTraversalValidationError(f"Origin URL must not be a rooted path: {raw_url!r}")

    probe = decoded if "://" in decoded else f"https://{decoded}"
    parsed_probe = urlsplit(probe)
    if parsed_probe.scheme.lower() not in {"http", "https"}:
        raise PathTraversalValidationError(
            f"Unsupported origin URL scheme: {parsed_probe.scheme!r}"
        )
    hostname = parsed_probe.hostname or ""
    if not hostname or hostname in {".", ".."} or ".." in hostname:
        raise PathTraversalValidationError(f"Unsafe hostname in origin URL: {raw_url!r}")
    for part in parsed_probe.path.split("/"):
        if part in {".", ".."}:
            raise PathTraversalValidationError(
                f"Relative dot-segments are not allowed in origin URL: {raw_url!r}"
            )

    normalized_origin = normalize_cache_origin(candidate)
    parsed_norm = urlsplit(normalized_origin)
    raw_segment = (
        f"{parsed_norm.netloc}{parsed_norm.path}"
        if parsed_norm.path and parsed_norm.path != "/"
        else (parsed_norm.netloc or parsed_norm.path)
    )
    sanitized = _SAFE_SEGMENT_SUB_RE.sub("_", raw_segment)
    if not sanitized or sanitized in {".", ".."}:
        raise PathTraversalValidationError(f"Invalid sanitized origin segment: {sanitized!r}")
    validate_partition_key(sanitized)
    return sanitized


def validate_profile_name(profile: str | None) -> str | None:
    """Validate an optional profile name against empty values and path traversal."""
    if profile is None:
        return None
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("Profile name must be a non-empty string.")
    if profile in {".", ".."}:
        raise PathTraversalValidationError(
            f"Partition key must not contain relative directory references: {profile!r}"
        )
    validate_partition_key(profile)
    return profile


def resolve_effective_profile(
    profile: str | None,
    *,
    sdk: Any = None,
) -> str | None:
    """Resolve explicit, SDK-bound, ambient, env, or config profile name and validate it."""
    if profile is not None:
        candidate: str | None = profile
    else:
        sdk_profile = extract_sdk_profile(sdk) if sdk is not None else None
        if sdk_profile is not None:
            candidate = sdk_profile
        else:
            ctx_profile = get_profile_context()
            if ctx_profile is not None:
                candidate = ctx_profile
            else:
                candidate, _ = resolve_ambient_profile_config()
    return validate_profile_name(candidate)


def resolve_store_origin(
    *,
    explicit_db_path: bool,
    base_url: str | None,
    sdk: Any,
    profile: str | None = None,
) -> str | None:
    """Determine normalized origin URL for store scoping, or ``None`` for unscoped explicit paths."""
    if base_url is not None:
        return base_url if base_url.strip() else "http://localhost"
    if explicit_db_path and profile is None:
        return None
    if is_simulation_mode_active(sdk):
        return SIMULATION_ORIGIN_SEGMENT
    if sdk is not None:
        return resolve_sdk_base_url(sdk)
    ctx_url = get_base_url_context()
    if ctx_url is not None:
        return ctx_url if ctx_url.strip() else "http://localhost"
    env_url = os.environ.get("IMEDNET_BASE_URL")
    if env_url is not None and env_url.strip():
        return env_url.strip()
    _, configured_base_url = resolve_ambient_profile_config(profile)
    if configured_base_url is not None and configured_base_url.strip():
        return configured_base_url.strip()
    return resolve_sdk_base_url(None)


def compute_scoped_db_path(
    base_db_path: Path,
    origin_url: str | None,
    *,
    profile: str | None = None,
) -> tuple[Path, bool]:
    """Compute validated ``(target_db_path, is_origin_scoped)`` with traversal checks."""
    ctx_study = get_study_context()
    if ctx_study:
        validate_partition_key(ctx_study)

    validated_profile = validate_profile_name(profile)
    root_dir = base_db_path.parent
    resolved_root = root_dir.resolve()
    if validated_profile is not None:
        profile_dir = root_dir / "profiles" / validated_profile
        resolved_profile = profile_dir.resolve()
        if resolved_profile == resolved_root or not resolved_profile.is_relative_to(resolved_root):
            raise PathTraversalValidationError(
                f"Resolved profile directory {resolved_profile} escapes base directory {resolved_root}"
            )
        base_dir = profile_dir
        resolved_base = resolved_profile
    else:
        base_dir = root_dir
        resolved_base = resolved_root

    if origin_url is None:
        if validated_profile is not None:
            return (base_dir / base_db_path.name, True)
        return (base_db_path, False)

    segment = (
        SIMULATION_ORIGIN_SEGMENT
        if origin_url == SIMULATION_ORIGIN_SEGMENT
        else sanitize_origin_segment(origin_url)
    )
    host_dir = base_dir / segment
    resolved_host = host_dir.resolve()
    if resolved_host == resolved_base or not resolved_host.is_relative_to(resolved_base):
        raise PathTraversalValidationError(
            f"Resolved target directory {resolved_host} escapes base directory {resolved_base}"
        )
    return (host_dir / base_db_path.name, True)


def is_within_imednet_store_dir(path: Path) -> bool:
    """Return True when *path* is ``.imednet`` or nested inside an ``.imednet`` directory."""
    return ".imednet" in path.parts


def ensure_secure_directory(target_dir: Path, *, harden_existing_leaf: bool) -> None:
    """Create ``target_dir`` and enforce ``0700`` permissions on created/store directories on POSIX."""
    missing_ancestors: list[Path] = []
    if os.name == "posix":
        probe = target_dir
        while not probe.exists() and probe != probe.parent:
            missing_ancestors.append(probe)
            probe = probe.parent

    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        return

    for created_dir in reversed(missing_ancestors):
        with suppress(OSError):
            os.chmod(created_dir, 0o700)
    if harden_existing_leaf or target_dir.name == ".imednet":
        with suppress(OSError):
            os.chmod(target_dir, 0o700)


def harden_posix_files(paths: Iterable[Path]) -> None:
    """Enforce ``0600`` owner-only permissions on existing files on POSIX systems."""
    if os.name != "posix":
        return
    for candidate in paths:
        if candidate.exists():
            with suppress(OSError):
                os.chmod(candidate, 0o600)


def is_ephemeral_memory_db(db_path: str | os.PathLike[str]) -> bool:
    """Return True when *db_path* targets an in-memory DuckDB instance."""
    stripped = os.fspath(db_path).strip().lower()
    return stripped == ":memory:" or stripped.startswith(":memory:")


def resolve_audit_lakehouse_db_path(
    db_path: str | Path | None = None,
    *,
    sdk: Any = None,
    profile: str | None = None,
) -> str:
    """Resolve the DuckDB lakehouse path from CLI arg, env override, or origin/profile-isolated home."""
    if db_path is not None:
        raw_str = os.fspath(db_path).strip()
        if raw_str:
            if is_ephemeral_memory_db(raw_str):
                return raw_str
            return str(expand_store_path(raw_str))

    raw_env = os.environ.get("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH")
    if raw_env and raw_env.strip():
        env_str = raw_env.strip()
        if is_ephemeral_memory_db(env_str):
            return env_str
        return str(expand_store_path(env_str))

    effective_profile = resolve_effective_profile(profile, sdk=sdk)
    base_db_path = resolve_dynamic_home() / ".imednet" / "audit_lakehouse.duckdb"
    origin_url = resolve_store_origin(
        explicit_db_path=False,
        base_url=None,
        sdk=sdk,
        profile=effective_profile,
    )
    resolved_db_path, _ = compute_scoped_db_path(
        base_db_path,
        origin_url,
        profile=effective_profile,
    )
    return str(resolved_db_path)
