"""Stateful incremental high-water mark tracker for workflow streams."""

from __future__ import annotations

import abc
import contextlib
import copy
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import uuid
from collections.abc import Generator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from imednet.spi.sinks import redact_uri
from imednet.spi.utils import (
    PathTraversalValidationError,
    mask_clinical_phi,
    redact_sensitive_payload,
    redact_sensitive_text,
    validate_path_segment,
)

from . import _airflow_cas
from ._store_paths import (
    ensure_secure_directory,
    expand_store_path,
    resolve_dynamic_home,
    resolve_effective_profile,
)

_STRUCTURED_SDTM_WATERMARK_KEYS: frozenset[str] = frozenset(
    {"sdtm_seq_watermarks", "sdtm_seq_counters", "sdtm_record_seqs"}
)
_STRUCTURED_SDTM_LINEAGE_FIELDS: frozenset[str] = frozenset(
    {"study_id", "domain", "usubjid", "seq_col", "seq_val"}
)


def _sanitize_structured_sdtm_watermarks(raw_map: Mapping[Any, Any]) -> dict[str, Any]:
    """Preserve map keys (even with TOKEN/SECRET substrings) while redacting string values."""
    clean: dict[str, Any] = {}
    for k, v in raw_map.items():
        key_str = str(k)
        if isinstance(v, int) and not isinstance(v, bool):
            clean[key_str] = v
        elif isinstance(v, str):
            clean[key_str] = redact_sensitive_text(v)
        else:
            clean[key_str] = redact_sensitive_payload(v)
    return clean


def _sanitize_structured_sdtm_lineage(raw_lineage: Mapping[Any, Any]) -> dict[str, Any]:
    """Preserve record_id keys and structural SDTM fields while masking PHI and redacting values."""
    clean: dict[str, Any] = {}
    for rec_key, entry in raw_lineage.items():
        rec_key_str = str(rec_key)
        if entry is None:
            continue
        if not isinstance(entry, Mapping):
            clean[rec_key_str] = redact_sensitive_payload(mask_clinical_phi(entry))
            continue
        clean_entry: dict[str, Any] = {}
        extra_fields: dict[str, Any] = {}
        for field_k, field_v in entry.items():
            field_k_str = str(field_k)
            if field_k_str in _STRUCTURED_SDTM_LINEAGE_FIELDS:
                if isinstance(field_v, str):
                    clean_entry[field_k_str] = redact_sensitive_text(field_v)
                elif field_v is None or (
                    isinstance(field_v, int) and not isinstance(field_v, bool)
                ):
                    clean_entry[field_k_str] = field_v
                else:
                    clean_entry[field_k_str] = redact_sensitive_payload(field_v)
            elif field_k_str == "dm_row" and isinstance(field_v, Mapping):
                masked_dm = mask_clinical_phi(dict(field_v))
                redacted_dm = redact_sensitive_payload(masked_dm)
                clean_entry["dm_row"] = (
                    redacted_dm if isinstance(redacted_dm, dict) else dict(field_v)
                )
            else:
                extra_fields[field_k_str] = field_v
        if extra_fields:
            sanitized_extra = redact_sensitive_payload(mask_clinical_phi(extra_fields))
            if isinstance(sanitized_extra, dict):
                clean_entry.update(sanitized_extra)
        clean[rec_key_str] = clean_entry
    return clean


def _sanitize_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Redact credentials and mask clinical PHI keys in stream checkpoint metadata."""
    if not isinstance(metadata, dict) or not metadata:
        return {}
    unstructured: dict[str, Any] = {}
    preserved_structured: dict[str, Any] = {}
    for k, v in metadata.items():
        if k == "sdtm_lineage" and isinstance(v, Mapping):
            preserved_structured[k] = _sanitize_structured_sdtm_lineage(v)
        elif k in _STRUCTURED_SDTM_WATERMARK_KEYS and isinstance(v, Mapping):
            preserved_structured[k] = _sanitize_structured_sdtm_watermarks(v)
        else:
            unstructured[k] = v
    sanitized: dict[str, Any] = {}
    if unstructured:
        masked = mask_clinical_phi(unstructured)
        redacted = redact_sensitive_payload(masked)
        if isinstance(redacted, dict):
            sanitized.update(redacted)
    sanitized.update(preserved_structured)
    return sanitized


def _validate_study_key(study_key: Any) -> str:
    """Validate a ledger study_key against blank values and path traversal."""
    if not isinstance(study_key, str):
        raise PathTraversalValidationError("Invalid study_key: segment must be a non-empty string.")
    validate_path_segment(study_key, name="study_key")
    return study_key


def _validate_stream_name(stream_name: Any) -> str:
    """Validate a ledger stream_name against blank values and path traversal."""
    if not isinstance(stream_name, str) or not stream_name or not stream_name.strip():
        raise PathTraversalValidationError("Invalid stream_name: segment must not be empty.")
    parts = stream_name.split("/")
    if any(not part or not part.strip() for part in parts):
        raise PathTraversalValidationError(
            "Invalid stream_name: empty path segments are not allowed."
        )
    for part in parts:
        validate_path_segment(part, name="stream_name")
    return stream_name


# Graceful fallback if fcntl is not available (e.g. non-UNIX environments)
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


class StreamExecutionStatus(str, Enum):
    """Execution status for workflow stream checkpoints."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"

    def __str__(self) -> str:
        """Return the string value of the execution status."""
        return self.value


class InvalidStateTransitionError(ValueError):
    """Raised when an invalid stream execution state transition is requested."""


TRANSITION_MATRIX: dict[StreamExecutionStatus | None, set[StreamExecutionStatus]] = {
    None: {
        StreamExecutionStatus.PENDING,
        StreamExecutionStatus.RUNNING,
        StreamExecutionStatus.SUCCESS,
        StreamExecutionStatus.FAILED,
    },
    StreamExecutionStatus.PENDING: {
        StreamExecutionStatus.PENDING,
        StreamExecutionStatus.RUNNING,
        StreamExecutionStatus.FAILED,
    },
    StreamExecutionStatus.RUNNING: {
        StreamExecutionStatus.SUCCESS,
        StreamExecutionStatus.FAILED,
    },
    StreamExecutionStatus.SUCCESS: {
        StreamExecutionStatus.PENDING,
        StreamExecutionStatus.RUNNING,
        StreamExecutionStatus.SUCCESS,
    },
    StreamExecutionStatus.FAILED: {
        StreamExecutionStatus.PENDING,
        StreamExecutionStatus.RUNNING,
        StreamExecutionStatus.FAILED,
    },
}

VALID_TRANSITIONS = TRANSITION_MATRIX


def _coerce_and_validate_status(status: StreamExecutionStatus | str) -> StreamExecutionStatus:
    """Coerces a status argument into StreamExecutionStatus or raises ValueError."""
    if isinstance(status, StreamExecutionStatus):
        return status
    if isinstance(status, str):
        try:
            return StreamExecutionStatus(status.lower())
        except ValueError as exc:
            valid_values = ", ".join(repr(s.value) for s in StreamExecutionStatus)
            raise ValueError(
                f"Invalid stream execution status '{status}'. Must be one of: {valid_values}."
            ) from exc
    raise ValueError(f"Status must be a StreamExecutionStatus or str, got {type(status).__name__}")


def _coerce_status_or_failed(raw_status: Any) -> StreamExecutionStatus:
    """Coerce a raw status value into StreamExecutionStatus, falling back to FAILED."""
    if isinstance(raw_status, StreamExecutionStatus):
        return raw_status
    if isinstance(raw_status, str):
        try:
            return StreamExecutionStatus(raw_status.lower())
        except ValueError:
            return StreamExecutionStatus.FAILED
    return StreamExecutionStatus.FAILED


def is_valid_transition(
    current_status: StreamExecutionStatus | str | None,
    target_status: StreamExecutionStatus | str,
) -> bool:
    """Checks whether transitioning from current_status to target_status is permitted."""
    resolved_current = None if current_status is None else _coerce_status_or_failed(current_status)

    try:
        resolved_target = _coerce_and_validate_status(target_status)
    except ValueError:
        return False

    allowed_targets = TRANSITION_MATRIX.get(resolved_current, set())
    return resolved_target in allowed_targets


def validate_transition(
    current_status: StreamExecutionStatus | str | None,
    target_status: StreamExecutionStatus | str,
) -> StreamExecutionStatus:
    """Validates and returns target_status if valid, or raises InvalidStateTransitionError."""
    try:
        resolved_target = _coerce_and_validate_status(target_status)
    except ValueError as exc:
        raise InvalidStateTransitionError(str(exc)) from exc

    resolved_current = None if current_status is None else _coerce_status_or_failed(current_status)

    allowed_targets = TRANSITION_MATRIX.get(resolved_current, set())
    if resolved_target not in allowed_targets:
        curr_str = resolved_current.value if resolved_current else "None"
        raise InvalidStateTransitionError(
            f"Cannot transition stream state from '{curr_str}' to '{resolved_target.value}'."
        )
    return resolved_target


class StreamState(BaseModel):
    """Schema for individual stream execution checkpoints."""

    last_timestamp: datetime | None = None
    records_processed: int = 0
    last_run_status: StreamExecutionStatus = StreamExecutionStatus.SUCCESS
    error_message: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    owner_pid: int | None = None
    owner_host: str | None = None
    lease_expires_at: datetime | None = None
    lease_id: str | None = None

    @field_validator("last_run_status", mode="before")
    @classmethod
    def _coerce_status(cls, v: Any) -> StreamExecutionStatus:
        return _coerce_status_or_failed(v)


class StudyState(BaseModel):
    """Schema for all streams in a given study context."""

    streams: dict[str, StreamState] = Field(default_factory=dict)


class LedgerState(BaseModel):
    """Schema for the entire ledger file containing all studies."""

    studies: dict[str, StudyState] = Field(default_factory=dict)


class BaseStateProvider(abc.ABC):
    """Abstract interface for managing high-water marks and state transactions."""

    @abc.abstractmethod
    def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
        """Returns the high-water mark timestamp for a given study and stream."""

    def get_last_status(self, study_key: str, stream_name: str) -> StreamExecutionStatus | None:
        """Returns the last execution status for a given study and stream."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        return None

    @abc.abstractmethod
    def set_last_timestamp(
        self,
        study_key: str,
        stream_name: str,
        timestamp: datetime | None,
        records_processed: int = 0,
        status: StreamExecutionStatus | str = StreamExecutionStatus.SUCCESS,
        error_message: str | None = None,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
    ) -> None:
        """Sets the high-water mark timestamp atomically."""

    @abc.abstractmethod
    @contextlib.contextmanager
    def transaction(
        self,
        study_key: str,
        stream_name: str,
        fallback_timestamp: datetime | None = None,
        *,
        lease_ttl_seconds: float | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        """Context manager for transactional state tracking."""

    @contextlib.contextmanager
    def batch_transaction(
        self,
        study_key: str,
        stream_names: Sequence[str],
        fallback_timestamp: datetime | None = None,
        *,
        lease_ttl_seconds: float | None = None,
    ) -> Generator[dict[str, dict[str, Any]], None, None]:
        """Context manager for transactional state tracking across multiple streams in one study."""
        _validate_study_key(study_key)
        unique_streams = list(dict.fromkeys(stream_names))
        for stream_name in unique_streams:
            _validate_stream_name(stream_name)
        with contextlib.ExitStack() as stack:
            tx_map: dict[str, dict[str, Any]] = {}
            for stream_name in unique_streams:
                tx_map[stream_name] = stack.enter_context(
                    self.transaction(
                        study_key,
                        stream_name,
                        fallback_timestamp=fallback_timestamp,
                        lease_ttl_seconds=lease_ttl_seconds,
                    )
                )
            yield tx_map

    @abc.abstractmethod
    def delete_entry(
        self,
        study_key: str,
        stream_name: str | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """Deletes a study or specific stream entry from the state.

        Returns ``True`` if the entry existed and was removed, ``False`` otherwise.
        """

    @abc.abstractmethod
    def read_state(self) -> LedgerState:
        """Reads and validates the current full state (for CLI display)."""

    def get_sdtm_lineage(self, study_key: str, stream_name: str) -> dict[str, Any]:
        """Return persisted SDTM sidecar lineage and monotonic sequence watermarks."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        state = self.read_state()
        study = state.studies.get(study_key)
        if not study:
            return {"sdtm_lineage": {}, "sdtm_seq_watermarks": {}}
        stream = study.streams.get(stream_name)
        if not stream or not isinstance(stream.metadata, dict):
            return {"sdtm_lineage": {}, "sdtm_seq_watermarks": {}}
        raw_lin = stream.metadata.get("sdtm_lineage")
        raw_wm = stream.metadata.get("sdtm_seq_watermarks")
        return {
            "sdtm_lineage": (
                {k: copy.deepcopy(v) for k, v in raw_lin.items() if v is not None}
                if isinstance(raw_lin, dict)
                else {}
            ),
            "sdtm_seq_watermarks": copy.deepcopy(raw_wm) if isinstance(raw_wm, dict) else {},
        }

    def record_sdtm_lineage(
        self,
        study_key: str,
        stream_name: str,
        lineage_updates: Mapping[str, dict[str, Any] | None] | None = None,
        seq_watermarks: Mapping[str, int] | None = None,
    ) -> None:
        """Persist SDTM sidecar lineage and monotonic sequence watermarks."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        _ = (study_key, stream_name, lineage_updates, seq_watermarks)


def _merge_preserved_lineage_metadata(
    existing_meta: Mapping[str, Any] | None,
    incoming_meta: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge incoming checkpoint metadata while preserving SDTM sidecar lineage and watermarks."""
    merged: dict[str, Any] = dict(incoming_meta) if isinstance(incoming_meta, Mapping) else {}
    prior_lin = existing_meta.get("sdtm_lineage") if isinstance(existing_meta, Mapping) else None
    inc_lin = merged.get("sdtm_lineage")
    if isinstance(prior_lin, Mapping) or isinstance(inc_lin, Mapping):
        combined_lin: dict[str, Any] = (
            {str(k): copy.deepcopy(v) for k, v in prior_lin.items() if isinstance(v, Mapping)}
            if isinstance(prior_lin, Mapping)
            else {}
        )
        if isinstance(inc_lin, Mapping):
            for rk, rv in inc_lin.items():
                if rv is None:
                    combined_lin.pop(str(rk), None)
                elif isinstance(rv, Mapping):
                    combined_lin[str(rk)] = copy.deepcopy(dict(rv))
        if combined_lin:
            merged["sdtm_lineage"] = combined_lin
        else:
            merged.pop("sdtm_lineage", None)

    prior_wm = (
        existing_meta.get("sdtm_seq_watermarks") if isinstance(existing_meta, Mapping) else None
    )
    inc_wm = merged.get("sdtm_seq_watermarks")
    if isinstance(prior_wm, Mapping) or isinstance(inc_wm, Mapping):
        combined_wm: dict[str, int] = {}
        if isinstance(prior_wm, Mapping):
            for wk, wv in prior_wm.items():
                if isinstance(wv, int) and not isinstance(wv, bool):
                    combined_wm[str(wk)] = wv
        if isinstance(inc_wm, Mapping):
            for wk, wv in inc_wm.items():
                if isinstance(wv, int) and not isinstance(wv, bool):
                    combined_wm[str(wk)] = max(combined_wm.get(str(wk), 0), wv)
        if combined_wm:
            merged["sdtm_seq_watermarks"] = combined_wm

    return merged


DEFAULT_LEDGER_PATH: str = os.environ.get(
    "IMEDNET_WORKFLOW_LEDGER_PATH",
    str(Path.home() / ".imednet" / "pipeline_ledger.json"),
)
DEFAULT_LEASE_TTL_SECONDS: float = 3600.0


def _normalize_optional_utc(ts: datetime | None) -> datetime | None:
    """Normalize an optional datetime into timezone-aware UTC."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _parse_optional_timestamp(raw: Any) -> datetime | None:
    """Parse an optional ISO-8601 timestamp string or datetime into UTC."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _normalize_optional_utc(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        return _normalize_optional_utc(datetime.fromisoformat(stripped))
    return None


def _is_pid_alive(pid: int) -> bool:
    """Return True if a local OS process with the given PID exists and is not a zombie."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        with contextlib.suppress(OSError):
            content = stat_path.read_text(encoding="utf-8")
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
    return True


def _check_stale_running(
    owner_pid: int | None,
    owner_host: str | None,
    lease_expires_at: datetime | None,
    *,
    now: datetime | None = None,
) -> str | None:
    """Return a recovery reason if a RUNNING stream lease is stale, or None if still active."""
    current_time = now if now is not None else datetime.now(UTC)
    normalized_expiry = _normalize_optional_utc(lease_expires_at)
    if normalized_expiry is not None and current_time >= normalized_expiry:
        return f"lease expired at {normalized_expiry.isoformat()}"

    current_host = socket.gethostname()
    if (
        (owner_host is None or owner_host == current_host)
        and owner_pid is not None
        and not _is_pid_alive(owner_pid)
    ):
        host_label = owner_host or current_host
        return f"owner process {owner_pid} on {host_label} is no longer running"

    return None


def _has_lease_metadata(
    owner_pid: int | None,
    owner_host: str | None,
    lease_expires_at: datetime | None,
    lease_id: str | None,
) -> bool:
    """Return True if at least one transaction lease attribute is populated."""
    return any(val is not None for val in (owner_pid, owner_host, lease_expires_at, lease_id))


def _has_active_running_lease(
    status: StreamExecutionStatus | None,
    owner_pid: int | None,
    owner_host: str | None,
    lease_expires_at: datetime | None,
    lease_id: str | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if a stream holds an active (non-stale) RUNNING transaction lease."""
    if status != StreamExecutionStatus.RUNNING:
        return False
    if not _has_lease_metadata(owner_pid, owner_host, lease_expires_at, lease_id):
        return False
    return (
        _check_stale_running(
            owner_pid,
            owner_host,
            lease_expires_at,
            now=now,
        )
        is None
    )


def _matches_lease_owner(
    *,
    status: StreamExecutionStatus | None,
    current_pid: int | None,
    current_host: str | None,
    current_lease_id: str | None,
    expected_pid: int,
    expected_host: str,
    expected_lease_id: str,
) -> bool:
    """Return True when the persisted stream still holds the expected transaction lease."""
    return (
        status == StreamExecutionStatus.RUNNING
        and current_pid == expected_pid
        and current_host == expected_host
        and current_lease_id == expected_lease_id
    )


def _validate_unforced_set_transition(
    *,
    study_key: str,
    stream_name: str,
    current_status: StreamExecutionStatus | None,
    validated_status: StreamExecutionStatus,
    owner_pid: int | None,
    owner_host: str | None,
    lease_expires_at: datetime | None,
    lease_id: str | None,
) -> None:
    """Enforce active RUNNING lease guards and stale-lease overrides on unforced updates."""
    if current_status == StreamExecutionStatus.RUNNING:
        now = datetime.now(UTC)
        if _has_active_running_lease(
            current_status,
            owner_pid,
            owner_host,
            lease_expires_at,
            lease_id,
            now=now,
        ):
            raise InvalidStateTransitionError(
                f"Cannot modify stream '{stream_name}' for study '{study_key}' "
                "while an active RUNNING lease is held; pass force=True to override."
            )
        if (
            _has_lease_metadata(owner_pid, owner_host, lease_expires_at, lease_id)
            and validated_status in TRANSITION_MATRIX[StreamExecutionStatus.FAILED]
        ):
            current_status = StreamExecutionStatus.FAILED
    validate_transition(current_status, validated_status)


class FileStateProvider(BaseStateProvider):
    """Manages transactional state bookmarks per study using a local JSON file."""

    def __init__(
        self,
        ledger_path: str | Path = DEFAULT_LEDGER_PATH,
        *,
        profile: str | None = None,
        lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> None:
        """Initialize the extraction state ledger.

        Args:
            ledger_path: Path to the JSON file where state is persisted.
            profile: Optional profile name for directory isolation under
                ``~/.imednet/profiles/<profile>/pipeline_ledger.json``.
            lease_ttl_seconds: Lease duration in seconds for active RUNNING transactions.
        """
        effective_profile = resolve_effective_profile(profile)
        self.profile: str | None = effective_profile
        if effective_profile is None:
            if ledger_path == DEFAULT_LEDGER_PATH and "IMEDNET_WORKFLOW_LEDGER_PATH" in os.environ:
                ledger_path = os.environ["IMEDNET_WORKFLOW_LEDGER_PATH"]
            self.ledger_path = Path(ledger_path)
        else:
            if ledger_path == DEFAULT_LEDGER_PATH:
                if "IMEDNET_WORKFLOW_LEDGER_PATH" in os.environ:
                    base_path = expand_store_path(os.environ["IMEDNET_WORKFLOW_LEDGER_PATH"])
                else:
                    base_path = resolve_dynamic_home() / ".imednet" / "pipeline_ledger.json"
            else:
                base_path = expand_store_path(ledger_path)
            root_dir = base_path.parent
            profile_dir = root_dir / "profiles" / effective_profile
            resolved_root = root_dir.resolve()
            resolved_profile = profile_dir.resolve()
            if resolved_profile == resolved_root or not resolved_profile.is_relative_to(
                resolved_root
            ):
                raise PathTraversalValidationError(
                    f"Resolved profile directory {resolved_profile} escapes base directory {resolved_root}"
                )
            self.ledger_path = profile_dir / base_path.name
        self._lock_path = self.ledger_path.with_suffix(".lock")
        self.lease_ttl_seconds = lease_ttl_seconds

    def _ensure_parent_dir(self, target_dir: Path) -> None:
        """Create *target_dir*, enforcing ``0700`` POSIX permissions when profile-isolated."""
        if self.profile is not None:
            ensure_secure_directory(target_dir, harden_existing_leaf=True)
        else:
            target_dir.mkdir(parents=True, exist_ok=True)

    def _ensure_ledger_exists(self) -> None:
        """Ensure the ledger file and its parent directory exist."""
        if not self.ledger_path.exists():
            self._ensure_parent_dir(self.ledger_path.parent)
            with open(self.ledger_path, "w", encoding="utf-8") as f:
                json.dump({"studies": {}}, f, indent=2)

    @contextlib.contextmanager
    def _lock(self) -> Generator[None, None, None]:
        """Cross-process file lock using flock on UNIX."""
        self._ensure_parent_dir(self._lock_path.parent)
        if sys.platform == "win32" or fcntl is None or not hasattr(fcntl, "flock"):
            # Fallback for systems without fcntl (e.g. Windows)
            yield
            return

        with open(self._lock_path, "w") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def read_state(self) -> LedgerState:
        """Reads and validates the current ledger state."""
        self._ensure_ledger_exists()
        with open(self.ledger_path, encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                # If file is empty or corrupted, fallback to empty ledger
                return LedgerState(studies={})
        return LedgerState.model_validate(data)

    def write_state(self, state: LedgerState) -> None:
        """Writes the ledger state atomically using a temporary file."""
        self._ensure_parent_dir(self.ledger_path.parent)
        # Serialize first to ensure the data is perfectly valid
        serialized = state.model_dump_json(indent=2)

        dir_name = self.ledger_path.parent
        # Write to temp file in the same directory, then rename atomically
        with tempfile.NamedTemporaryFile("w", dir=dir_name, delete=False, encoding="utf-8") as tf:
            tf.write(serialized)
            temp_name = tf.name

        try:
            os.replace(temp_name, self.ledger_path)
        except Exception:
            # Cleanup temp file on failure
            if os.path.exists(temp_name):
                os.remove(temp_name)
            raise

    def _read_locked_stream(self, study_key: str, stream_name: str) -> StreamState | None:
        """Validate identifiers and read a single StreamState under the file lock."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        with self._lock():
            study = self.read_state().studies.get(study_key)
            return study.streams.get(stream_name) if study else None

    def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
        """Returns the high-water mark timestamp for a given study and stream."""
        stream = self._read_locked_stream(study_key, stream_name)
        return _normalize_optional_utc(stream.last_timestamp) if stream else None

    def get_last_status(self, study_key: str, stream_name: str) -> StreamExecutionStatus | None:
        """Returns the last execution status for a given study and stream."""
        stream = self._read_locked_stream(study_key, stream_name)
        return stream.last_run_status if stream else None

    def set_last_timestamp(
        self,
        study_key: str,
        stream_name: str,
        timestamp: datetime | None,
        records_processed: int = 0,
        status: StreamExecutionStatus | str = StreamExecutionStatus.SUCCESS,
        error_message: str | None = None,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
    ) -> None:
        """Sets the high-water mark timestamp atomically."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        validated_status = _coerce_and_validate_status(status)

        with self._lock():
            state = self.read_state()
            study = state.studies.setdefault(study_key, StudyState())

            current_stream = study.streams.get(stream_name)
            if not force:
                _validate_unforced_set_transition(
                    study_key=study_key,
                    stream_name=stream_name,
                    current_status=current_stream.last_run_status if current_stream else None,
                    validated_status=validated_status,
                    owner_pid=current_stream.owner_pid if current_stream else None,
                    owner_host=current_stream.owner_host if current_stream else None,
                    lease_expires_at=current_stream.lease_expires_at if current_stream else None,
                    lease_id=current_stream.lease_id if current_stream else None,
                )

            normalized_ts = _normalize_optional_utc(timestamp)
            prior_meta = current_stream.metadata if current_stream else None
            merged_meta = _merge_preserved_lineage_metadata(prior_meta, metadata)
            redacted_meta = _sanitize_metadata(merged_meta)

            study.streams[stream_name] = StreamState(
                last_timestamp=normalized_ts,
                records_processed=records_processed,
                last_run_status=validated_status,
                error_message=error_message,
                metadata=redacted_meta,
            )
            self.write_state(state)

    def get_sdtm_lineage(self, study_key: str, stream_name: str) -> dict[str, Any]:
        """Return persisted SDTM sidecar lineage and sequence watermarks under file lock."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        with self._lock():
            return super().get_sdtm_lineage(study_key, stream_name)

    def record_sdtm_lineage(
        self,
        study_key: str,
        stream_name: str,
        lineage_updates: Mapping[str, dict[str, Any] | None] | None = None,
        seq_watermarks: Mapping[str, int] | None = None,
    ) -> None:
        """Atomically merge SDTM sidecar lineage and monotonic sequence watermarks into the ledger."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        if not lineage_updates and not seq_watermarks:
            return
        with self._lock():
            state = self.read_state()
            study = state.studies.setdefault(study_key, StudyState())
            current_stream = study.streams.get(stream_name)
            prior_meta = current_stream.metadata if current_stream else {}
            incoming: dict[str, Any] = {}
            if lineage_updates:
                incoming["sdtm_lineage"] = dict(lineage_updates)
            if seq_watermarks:
                incoming["sdtm_seq_watermarks"] = dict(seq_watermarks)
            merged_meta = _sanitize_metadata(
                _merge_preserved_lineage_metadata(prior_meta, incoming)
            )
            if current_stream is not None:
                current_stream.metadata = merged_meta
            else:
                study.streams[stream_name] = StreamState(
                    last_timestamp=None,
                    records_processed=0,
                    last_run_status=StreamExecutionStatus.SUCCESS,
                    metadata=merged_meta,
                )
            self.write_state(state)

    def _rollback_leased_streams(
        self,
        *,
        study_key: str,
        stream_names: Sequence[str],
        prior_ts_map: Mapping[str, datetime | None],
        prior_meta_map: Mapping[str, dict[str, Any]],
        tx_map: Mapping[str, dict[str, Any]],
        owner_pid: int,
        owner_host: str,
        lease_id: str,
        error_text: str,
    ) -> None:
        """Roll back non-displaced RUNNING streams to FAILED under the file lock."""
        with self._lock():
            state = self.read_state()
            study_entry = state.studies.get(study_key)
            if study_entry is None:
                return
            owned_streams = [
                s_name
                for s_name in stream_names
                if (running := study_entry.streams.get(s_name)) is not None
                and _matches_lease_owner(
                    status=running.last_run_status,
                    current_pid=running.owner_pid,
                    current_host=running.owner_host,
                    current_lease_id=running.lease_id,
                    expected_pid=owner_pid,
                    expected_host=owner_host,
                    expected_lease_id=lease_id,
                )
            ]
            if not owned_streams:
                return
            for s_name in owned_streams:
                validate_transition(StreamExecutionStatus.RUNNING, StreamExecutionStatus.FAILED)
                tx_data = tx_map[s_name]
                study_entry.streams[s_name] = StreamState(
                    last_timestamp=prior_ts_map[s_name],
                    records_processed=tx_data.get("records_processed", 0),
                    last_run_status=StreamExecutionStatus.FAILED,
                    error_message=error_text,
                    metadata=copy.deepcopy(prior_meta_map[s_name]),
                )
            self.write_state(state)

    def _commit_leased_streams(
        self,
        *,
        study_key: str,
        stream_names: Sequence[str],
        prior_ts_map: Mapping[str, datetime | None],
        prior_meta_map: Mapping[str, dict[str, Any]],
        tx_map: Mapping[str, dict[str, Any]],
        owner_pid: int,
        owner_host: str,
        lease_id: str,
    ) -> None:
        """Commit RUNNING streams to SUCCESS under the file lock, fencing displaced leases."""
        with self._lock():
            state = self.read_state()
            study_entry = state.studies.get(study_key)
            for s_name in stream_names:
                running_stream = study_entry.streams.get(s_name) if study_entry else None
                if running_stream is None or not _matches_lease_owner(
                    status=running_stream.last_run_status,
                    current_pid=running_stream.owner_pid,
                    current_host=running_stream.owner_host,
                    current_lease_id=running_stream.lease_id,
                    expected_pid=owner_pid,
                    expected_host=owner_host,
                    expected_lease_id=lease_id,
                ):
                    raise InvalidStateTransitionError(
                        f"Cannot commit displaced RUNNING lease for study '{study_key}' "
                        f"stream '{s_name}' "
                        f"(owner_pid={owner_pid}, owner_host={owner_host!r}, lease_id={lease_id!r})."
                    )

            assert study_entry is not None
            for s_name in stream_names:
                validate_transition(StreamExecutionStatus.RUNNING, StreamExecutionStatus.SUCCESS)
                tx_data = tx_map[s_name]
                raw_new_ts = tx_data.get("new_timestamp")
                commit_ts = (
                    _normalize_optional_utc(raw_new_ts)
                    if raw_new_ts is not None
                    else prior_ts_map[s_name]
                )
                raw_commit_meta = tx_data.get("metadata")
                running_stream = study_entry.streams.get(s_name)
                base_meta = _merge_preserved_lineage_metadata(
                    prior_meta_map[s_name],
                    running_stream.metadata if running_stream else None,
                )
                commit_meta = _merge_preserved_lineage_metadata(
                    base_meta,
                    raw_commit_meta if isinstance(raw_commit_meta, Mapping) else {},
                )
                redacted_commit_meta = _sanitize_metadata(commit_meta)
                study_entry.streams[s_name] = StreamState(
                    last_timestamp=commit_ts,
                    records_processed=tx_data.get("records_processed", 0),
                    last_run_status=StreamExecutionStatus.SUCCESS,
                    metadata=redacted_commit_meta,
                )
            self.write_state(state)

    @contextlib.contextmanager
    def _transact_file_streams(
        self,
        study_key: str,
        unique_streams: Sequence[str],
        fallback_timestamp: datetime | None,
        *,
        lease_ttl_seconds: float | None,
        persist_stale_failure: bool,
    ) -> Generator[dict[str, dict[str, Any]], None, None]:
        """Acquire, roll back, or commit RUNNING file leases across one or more streams."""
        fallback_utc = _normalize_optional_utc(fallback_timestamp)
        prior_ts_map: dict[str, datetime | None] = {}
        prior_meta_map: dict[str, dict[str, Any]] = {}
        tx_map: dict[str, dict[str, Any]] = {}
        owner_pid = os.getpid()
        owner_host = socket.gethostname()
        lease_id = uuid.uuid4().hex

        with self._lock():
            state = self.read_state()
            study = state.studies.setdefault(study_key, StudyState())
            now = datetime.now(UTC)
            stale_failures: dict[str, StreamState] = {}

            for stream_name in unique_streams:
                current_stream = study.streams.get(stream_name)
                current_status = current_stream.last_run_status if current_stream else None
                prior_ts = (
                    _normalize_optional_utc(current_stream.last_timestamp)
                    if current_stream
                    else None
                )
                prior_meta: dict[str, Any] = (
                    copy.deepcopy(dict(current_stream.metadata))
                    if current_stream is not None and isinstance(current_stream.metadata, dict)
                    else {}
                )
                prior_ts_map[stream_name] = prior_ts
                prior_meta_map[stream_name] = prior_meta
                effective_ts = prior_ts if prior_ts is not None else fallback_utc

                if current_stream is not None and current_status == StreamExecutionStatus.RUNNING:
                    stale_reason = _check_stale_running(
                        current_stream.owner_pid,
                        current_stream.owner_host,
                        current_stream.lease_expires_at,
                        now=now,
                    )
                    if stale_reason is not None:
                        validate_transition(current_status, StreamExecutionStatus.FAILED)
                        if persist_stale_failure:
                            stale_failures[stream_name] = StreamState(
                                last_timestamp=prior_ts,
                                records_processed=current_stream.records_processed,
                                last_run_status=StreamExecutionStatus.FAILED,
                                error_message=f"Recovered stale running stream: {stale_reason}",
                                metadata=copy.deepcopy(prior_meta),
                            )
                        current_status = StreamExecutionStatus.FAILED

                validate_transition(current_status, StreamExecutionStatus.RUNNING)
                tx_map[stream_name] = {
                    "last_timestamp": effective_ts,
                    "new_timestamp": None,
                    "records_processed": 0,
                    "metadata": copy.deepcopy(prior_meta),
                    "_lineage_hydrated": True,
                }

            if stale_failures:
                study.streams.update(stale_failures)
                self.write_state(state)

            ttl = self.lease_ttl_seconds if lease_ttl_seconds is None else lease_ttl_seconds
            lease_exp = now + timedelta(seconds=ttl)
            for stream_name in unique_streams:
                study.streams[stream_name] = StreamState(
                    last_timestamp=prior_ts_map[stream_name],
                    records_processed=0,
                    last_run_status=StreamExecutionStatus.RUNNING,
                    metadata=copy.deepcopy(prior_meta_map[stream_name]),
                    owner_pid=owner_pid,
                    owner_host=owner_host,
                    lease_expires_at=lease_exp,
                    lease_id=lease_id,
                )
            self.write_state(state)

        try:
            yield tx_map
        except BaseException as err:
            if isinstance(err, GeneratorExit):
                raise
            self._rollback_leased_streams(
                study_key=study_key,
                stream_names=unique_streams,
                prior_ts_map=prior_ts_map,
                prior_meta_map=prior_meta_map,
                tx_map=tx_map,
                owner_pid=owner_pid,
                owner_host=owner_host,
                lease_id=lease_id,
                error_text=str(err),
            )
            raise
        else:
            self._commit_leased_streams(
                study_key=study_key,
                stream_names=unique_streams,
                prior_ts_map=prior_ts_map,
                prior_meta_map=prior_meta_map,
                tx_map=tx_map,
                owner_pid=owner_pid,
                owner_host=owner_host,
                lease_id=lease_id,
            )

    @contextlib.contextmanager
    def transaction(
        self,
        study_key: str,
        stream_name: str,
        fallback_timestamp: datetime | None = None,
        *,
        lease_ttl_seconds: float | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        """Context manager for transactional state tracking.

        Yields a dict where user can record 'records_processed', 'new_timestamp', and 'metadata'.
        Saves automatically upon exiting the context with no exceptions.
        """
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        with self._transact_file_streams(
            study_key,
            (stream_name,),
            fallback_timestamp,
            lease_ttl_seconds=lease_ttl_seconds,
            persist_stale_failure=True,
        ) as tx_map:
            yield tx_map[stream_name]

    @contextlib.contextmanager
    def batch_transaction(
        self,
        study_key: str,
        stream_names: Sequence[str],
        fallback_timestamp: datetime | None = None,
        *,
        lease_ttl_seconds: float | None = None,
    ) -> Generator[dict[str, dict[str, Any]], None, None]:
        """Context manager for transactional state tracking across multiple streams in one study."""
        _validate_study_key(study_key)
        unique_streams = list(dict.fromkeys(stream_names))
        for stream_name in unique_streams:
            _validate_stream_name(stream_name)
        if not unique_streams:
            yield {}
            return
        with self._transact_file_streams(
            study_key,
            unique_streams,
            fallback_timestamp,
            lease_ttl_seconds=lease_ttl_seconds,
            persist_stale_failure=False,
        ) as tx_map:
            yield tx_map

    def delete_entry(
        self,
        study_key: str,
        stream_name: str | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """Deletes a study or specific stream entry from the ledger under the file lock.

        Returns ``True`` if the entry existed and was removed, ``False`` otherwise.
        """
        _validate_study_key(study_key)
        if stream_name is not None:
            _validate_stream_name(stream_name)
        with self._lock():
            state = self.read_state()
            if study_key not in state.studies:
                return False
            now = datetime.now(UTC)
            if stream_name is None:
                if not force:
                    for s_name, s_state in state.studies[study_key].streams.items():
                        if _has_active_running_lease(
                            s_state.last_run_status,
                            s_state.owner_pid,
                            s_state.owner_host,
                            s_state.lease_expires_at,
                            s_state.lease_id,
                            now=now,
                        ):
                            raise InvalidStateTransitionError(
                                f"Cannot reset study '{study_key}' while stream '{s_name}' "
                                "holds an active RUNNING lease; pass force=True to override."
                            )
                del state.studies[study_key]
            else:
                if stream_name not in state.studies[study_key].streams:
                    return False
                target = state.studies[study_key].streams[stream_name]
                if not force and _has_active_running_lease(
                    target.last_run_status,
                    target.owner_pid,
                    target.owner_host,
                    target.lease_expires_at,
                    target.lease_id,
                    now=now,
                ):
                    raise InvalidStateTransitionError(
                        f"Cannot reset stream '{stream_name}' for study '{study_key}' "
                        "while an active RUNNING lease is held; pass force=True to override."
                    )
                del state.studies[study_key].streams[stream_name]
            self.write_state(state)
        return True


# Backward compatibility alias
ExtractionStateLedger = FileStateProvider


class AirflowStateProvider(BaseStateProvider):
    """Manage transactional stream checkpoints using Airflow Variables."""

    DEFAULT_VARIABLE_PREFIX = "imednet_state"
    _LEASE_DESC_PREFIX = "imednet-lease:"

    def __init__(
        self,
        variable_prefix: str = DEFAULT_VARIABLE_PREFIX,
        *,
        profile: str | None = None,
        lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> None:
        """Initialize the Airflow Variable state provider.

        Args:
            variable_prefix: Prefix namespace for Airflow ``Variable`` checkpoint keys.
            profile: Optional profile name partitioning keys as
                ``<variable_prefix>:<encoded_profile>:<encoded_study_key>``.
            lease_ttl_seconds: Duration in seconds before an active ``RUNNING`` lease expires.
        """
        cleaned_prefix = variable_prefix.strip().rstrip(":")
        self.variable_prefix = cleaned_prefix or self.DEFAULT_VARIABLE_PREFIX
        self.profile: str | None = resolve_effective_profile(profile)
        self.lease_ttl_seconds = lease_ttl_seconds

    @staticmethod
    def _encode_key_part(value: str) -> str:
        """Encode a key segment using RFC 3986 unreserved characters safe for FastAPI paths."""
        return re.sub(
            r"[^A-Za-z0-9_-]",
            lambda m: "".join(f"~{b:02x}" for b in m.group(0).encode("utf-8")),
            value,
        )

    @staticmethod
    def _decode_key_part(encoded: str) -> str:
        """Decode a key segment previously encoded with :meth:`_encode_key_part`."""
        return re.sub(
            r"(?:~[0-9a-fA-F]{2})+",
            lambda m: bytes.fromhex(m.group(0).replace("~", "")).decode("utf-8", errors="replace"),
            encoded,
        )

    def _root_prefix(self) -> str:
        """Return the active key namespace prefix including optional encoded profile."""
        if self.profile is not None:
            return f"{self.variable_prefix}:{self._encode_key_part(self.profile)}:"
        return f"{self.variable_prefix}:"

    def _get_study_variable_key(self, study_key: str) -> str:
        """Return the deterministic consolidated Airflow Variable key bound to a Study."""
        return f"{self._root_prefix()}{self._encode_key_part(study_key)}"

    def _study_prefix(self, study_key: str) -> str:
        """Return the legacy per-stream Airflow Variable key prefix for a specific Study."""
        return f"{self._get_study_variable_key(study_key)}:"

    def _get_variable_key(self, study_key: str, stream_name: str | None = None) -> str:
        """Return the consolidated Study Variable key or legacy per-stream Variable key."""
        if stream_name is None:
            return self._get_study_variable_key(study_key)
        return f"{self._study_prefix(study_key)}{self._encode_key_part(stream_name)}"

    def _parse_study_variable_key(self, key: str) -> str | None:
        """Decode ``study_key`` from a consolidated ``<root_prefix><encoded_study>`` Variable key."""
        root_prefix = self._root_prefix()
        if not key.startswith(root_prefix):
            return None
        remainder = key[len(root_prefix) :]
        if not remainder or ":" in remainder:
            return None
        return self._decode_key_part(remainder)

    def _parse_variable_key(self, key: str) -> tuple[str, str] | None:
        """Decode ``(study_key, stream_name)`` from a legacy per-stream Airflow Variable key."""
        root_prefix = self._root_prefix()
        if not key.startswith(root_prefix):
            return None
        remainder = key[len(root_prefix) :]
        encoded_study, sep, encoded_stream = remainder.partition(":")
        if not sep or not encoded_study or not encoded_stream:
            return None
        return self._decode_key_part(encoded_study), self._decode_key_part(encoded_stream)

    @staticmethod
    def _airflow_available() -> bool:
        """Return True when the ``airflow`` package is importable."""
        if "airflow" in sys.modules and sys.modules["airflow"] is None:
            return False
        try:
            import airflow  # noqa: F401
        except ImportError:
            return False
        return True

    @classmethod
    def _has_active_task_sdk_comms(cls) -> bool:
        """Return True when running inside an Airflow 3 Task SDK supervisor or SDK stub."""
        if not cls._airflow_available():
            return False
        try:
            from airflow.sdk import Variable as SdkVariable
        except ImportError:
            return False
        if SdkVariable is None:
            return False
        try:
            from airflow.sdk.execution_time import task_runner
        except ImportError:
            return True
        return getattr(task_runner, "SUPERVISOR_COMMS", None) is not None

    @staticmethod
    def _ensure_orm_session() -> None:
        """Ensure Airflow's SQLAlchemy Session factory is initialized for out-of-task calls."""
        try:
            from airflow import settings

            if getattr(settings, "Session", None) is None:
                configure_orm = getattr(settings, "configure_orm", None)
                if callable(configure_orm):
                    configure_orm()
        except Exception:  # noqa: S110
            pass

    @classmethod
    @contextlib.contextmanager
    def _open_orm_read_session(cls) -> Generator[Any, None, None]:
        """Open a read-only SQLAlchemy session without emitting an implicit commit."""
        cls._ensure_orm_session()
        from airflow import settings

        session_factory = getattr(settings, "Session", None)
        if callable(session_factory):
            with session_factory() as session:
                yield session
            return
        from airflow.utils.session import create_session

        with create_session() as session:
            yield session

    @staticmethod
    def _deserialize_json_dict(raw_val: Any) -> dict[str, Any] | None:
        """Normalize an Airflow Variable value into a JSON dictionary or None."""
        if isinstance(raw_val, str):
            try:
                raw_val = json.loads(raw_val)
            except json.JSONDecodeError:
                return None
        return raw_val if isinstance(raw_val, dict) else None

    def _read_variable(self, key: str) -> dict[str, Any] | None:
        """Read and deserialize a checkpoint JSON payload from Airflow Variables."""
        if not self._airflow_available():
            return None

        raw_val: Any = None
        if self._has_active_task_sdk_comms():
            from airflow.sdk import Variable as SdkVariable

            try:
                raw_val = SdkVariable.get(key, default=None, deserialize_json=True)
            except (json.JSONDecodeError, ValueError):
                return None
        else:
            try:
                from airflow.models.variable import Variable as ModelVariable
            except ImportError:
                return None
            self._ensure_orm_session()
            try:
                raw_val = ModelVariable.get(key, default_var=None, deserialize_json=True)
            except (json.JSONDecodeError, ValueError):
                return None

        return self._deserialize_json_dict(raw_val)

    def _write_variable(self, key: str, payload: dict[str, Any]) -> None:
        """Persist a checkpoint JSON payload to Airflow Variables."""
        if not self._airflow_available():
            return

        if self._has_active_task_sdk_comms():
            from airflow.sdk import Variable as SdkVariable

            SdkVariable.set(key, payload, serialize_json=True)
            return

        try:
            from airflow.models.variable import Variable as ModelVariable
        except ImportError:
            return
        self._ensure_orm_session()
        if hasattr(ModelVariable, "description") and hasattr(ModelVariable, "_val"):
            raw_streams = payload.get("streams")
            description = (
                self._compute_lease_description(raw_streams)
                if isinstance(raw_streams, Mapping)
                else None
            )
            ModelVariable.set(key, payload, description=description, serialize_json=True)
        else:
            ModelVariable.set(key, payload, serialize_json=True)

    def _key_matches_study(
        self,
        key: str,
        study_key: str,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        """Return True only when ``key`` and optional ``payload`` match ``study_key`` exactly."""
        return _airflow_cas.key_matches_study(self, key, study_key, payload)

    def _list_variable_keys(self, prefix: str) -> list[str]:
        """List Airflow Variable keys matching literal ``prefix`` with wildcards escaped."""
        return _airflow_cas.list_airflow_variable_keys(self, prefix)

    def _delete_listed_variable_key(self, key: str) -> None:
        """Delete a listed Airflow Variable key without issuing a pre-delete GetVariable read."""
        if not self._airflow_available():
            return

        if self._has_active_task_sdk_comms():
            from airflow.sdk import Variable as SdkVariable

            SdkVariable.delete(key)
            return

        try:
            from airflow.models.variable import Variable as ModelVariable
        except ImportError:
            return
        self._ensure_orm_session()
        ModelVariable.delete(key)

    @staticmethod
    def _parse_timestamp(payload: dict[str, Any] | None) -> datetime | None:
        """Extract a timezone-aware UTC timestamp from a checkpoint payload."""
        if not payload or "last_timestamp" not in payload:
            return None
        raw_ts = payload["last_timestamp"]
        if not isinstance(raw_ts, str):
            return None
        with contextlib.suppress(ValueError):
            return _parse_optional_timestamp(raw_ts)
        return None

    @staticmethod
    def _parse_status(payload: dict[str, Any] | None) -> StreamExecutionStatus | None:
        """Extract a validated StreamExecutionStatus from a checkpoint payload."""
        if not payload or "status" not in payload:
            return None
        return _coerce_status_or_failed(payload["status"])

    @classmethod
    def _extract_study_streams(
        cls,
        payload: dict[str, Any],
        fallback_study_key: str,
    ) -> tuple[str, dict[str, dict[str, Any]]]:
        """Extract ``(study_key, streams_map)`` from a consolidated Study Variable payload."""
        raw_study = payload.get("study_key")
        resolved_study = (
            raw_study if isinstance(raw_study, str) and raw_study else fallback_study_key
        )
        raw_streams = payload.get("streams")
        if isinstance(raw_streams, dict):
            valid_streams = {
                str(s_name): dict(s_val)
                for s_name, s_val in raw_streams.items()
                if isinstance(s_name, str) and s_name and isinstance(s_val, dict)
            }
            return resolved_study, valid_streams

        if "status" not in payload and "last_timestamp" not in payload:
            flat_streams = {
                str(s_name): dict(s_val)
                for s_name, s_val in payload.items()
                if isinstance(s_name, str)
                and s_name != "study_key"
                and isinstance(s_val, dict)
                and ("status" in s_val or "last_timestamp" in s_val)
            }
            if flat_streams:
                return resolved_study, flat_streams
        return resolved_study, {}

    @classmethod
    def _payload_to_stream_state(cls, entry: dict[str, Any]) -> StreamState | None:
        """Validate and convert a raw stream checkpoint dictionary into StreamState."""
        ts = cls._parse_timestamp(entry)
        if ts is None and "status" not in entry:
            return None

        owner_pid_val, owner_host_val, lease_exp_val, lease_id_val = cls._extract_lease_fields(
            entry
        )

        status = cls._parse_status(entry) or StreamExecutionStatus.SUCCESS
        raw_processed = entry.get("records_processed", 0)
        records_processed = (
            raw_processed
            if isinstance(raw_processed, int) and not isinstance(raw_processed, bool)
            else 0
        )
        raw_error = entry.get("error_message")
        raw_meta = entry.get("metadata")
        return StreamState(
            last_timestamp=ts,
            records_processed=records_processed,
            last_run_status=status,
            error_message=raw_error if isinstance(raw_error, str) else None,
            metadata=raw_meta if isinstance(raw_meta, dict) else {},
            owner_pid=owner_pid_val,
            owner_host=owner_host_val,
            lease_expires_at=lease_exp_val,
            lease_id=lease_id_val,
        )

    @staticmethod
    def _build_stream_payload(
        *,
        study_key: str,
        stream_name: str,
        timestamp: datetime | None,
        records_processed: int = 0,
        status: StreamExecutionStatus = StreamExecutionStatus.SUCCESS,
        error_message: str | None = None,
        metadata: dict[str, Any] | None = None,
        owner_pid: int | None = None,
        owner_host: str | None = None,
        lease_expires_at: datetime | None = None,
        lease_id: str | None = None,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        """Build a secret-redacted checkpoint payload for a single stream."""
        normalized_ts = _normalize_optional_utc(timestamp)
        normalized_lease = _normalize_optional_utc(lease_expires_at)
        redacted_error = (
            redact_sensitive_text(str(redact_sensitive_payload(redact_uri(error_message))))
            if error_message is not None
            else None
        )
        redacted_meta = _sanitize_metadata(metadata)
        effective_lease_id = lease_id if lease_id is not None else lease_token
        effective_lease_token = lease_token if lease_token is not None else lease_id
        payload: dict[str, Any] = {
            "study_key": study_key,
            "stream_name": stream_name,
            "last_timestamp": normalized_ts.isoformat() if normalized_ts is not None else None,
            "records_processed": records_processed,
            "status": status.value,
            "error_message": redacted_error,
            "metadata": redacted_meta,
            "owner_pid": owner_pid,
            "owner_host": owner_host,
            "lease_expires_at": (
                normalized_lease.isoformat() if normalized_lease is not None else None
            ),
            "lease_id": effective_lease_id,
        }
        if effective_lease_token is not None:
            payload["lease_token"] = effective_lease_token
        return payload

    def _read_stream_entry(self, study_key: str, stream_name: str) -> dict[str, Any] | None:
        """Read a single stream checkpoint from consolidated Study key or legacy fallback."""
        if not self._airflow_available():
            return None

        study_var_key = self._get_study_variable_key(study_key)
        legacy_var_key = self._get_variable_key(study_key, stream_name)

        if self._has_active_task_sdk_comms():
            consolidated = self._read_variable(study_var_key)
            if consolidated is not None:
                if not self._key_matches_study(study_var_key, study_key, consolidated):
                    return None
                _, streams = self._extract_study_streams(consolidated, study_key)
                return streams.get(stream_name)
            legacy_payload = self._read_variable(legacy_var_key)
            if legacy_payload is not None and not self._key_matches_study(
                legacy_var_key, study_key, legacy_payload
            ):
                return None
            return legacy_payload

        try:
            from airflow.models.variable import Variable as ModelVariable
            from sqlalchemy import select
        except ImportError:
            return None

        found: dict[str, dict[str, Any] | None] = {}
        with self._open_orm_read_session() as session:
            rows = session.scalars(
                select(ModelVariable).where(ModelVariable.key.in_([study_var_key, legacy_var_key]))
            ).all()
            for row in rows:
                found[str(row.key)] = self._deserialize_json_dict(row.val)

        if study_var_key in found:
            consolidated = found[study_var_key]
            if consolidated is None or not self._key_matches_study(
                study_var_key, study_key, consolidated
            ):
                return None
            _, streams = self._extract_study_streams(consolidated, study_key)
            return streams.get(stream_name)
        legacy_found = found.get(legacy_var_key)
        if legacy_found is not None and not self._key_matches_study(
            legacy_var_key, study_key, legacy_found
        ):
            return None
        return legacy_found

    def _load_study_state(
        self,
        study_key: str,
    ) -> tuple[str, dict[str, dict[str, Any]], list[str]]:
        """Load consolidated Study checkpoints, falling back to legacy per-stream keys."""
        if not self._airflow_available():
            return study_key, {}, []

        study_var_key = self._get_study_variable_key(study_key)
        legacy_prefix = self._study_prefix(study_key)

        if self._has_active_task_sdk_comms():
            consolidated = self._read_variable(study_var_key)
            if consolidated is not None and self._key_matches_study(
                study_var_key, study_key, consolidated
            ):
                resolved_study, streams = self._extract_study_streams(consolidated, study_key)
                return resolved_study, streams, []

            legacy_keys = [
                k
                for k in sorted(self._list_variable_keys(legacy_prefix))
                if self._key_matches_study(k, study_key)
            ]
            if not legacy_keys:
                return study_key, {}, []

            legacy_entries: list[tuple[str, dict[str, Any]]] = []
            for legacy_key in legacy_keys:
                entry = self._read_variable(legacy_key)
                if not entry or not self._key_matches_study(legacy_key, study_key, entry):
                    continue
                legacy_entries.append((legacy_key, entry))
            resolved_study, streams = _airflow_cas.merge_legacy_stream_entries(
                self,
                study_key,
                legacy_entries,
            )
            return resolved_study, streams, [legacy_key for legacy_key, _ in legacy_entries]

        snapshot = _airflow_cas.load_orm_cas_snapshot(self, study_key)
        return snapshot.resolved_study, snapshot.streams, snapshot.legacy_keys

    @classmethod
    def _compute_lease_description(cls, streams: Mapping[str, Mapping[str, Any]]) -> str | None:
        """Compute an unencrypted SHA-256 ETag when any stream holds a RUNNING lease."""
        has_leased_running = False
        for entry in streams.values():
            if not isinstance(entry, Mapping):
                continue
            entry_dict = dict(entry)
            status = cls._parse_status(entry_dict)
            owner_pid, owner_host, lease_exp, lease_id = cls._extract_lease_fields(entry_dict)
            if status == StreamExecutionStatus.RUNNING and _has_lease_metadata(
                owner_pid, owner_host, lease_exp, lease_id
            ):
                has_leased_running = True
                break
        if not has_leased_running:
            return None
        canonical = json.dumps(streams, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return f"{cls._LEASE_DESC_PREFIX}{digest}"

    def _save_study_state(
        self,
        study_key: str,
        streams: dict[str, dict[str, Any]],
        *,
        legacy_keys_to_delete: Sequence[str] = (),
    ) -> str | None:
        """Persist consolidated Study checkpoints and delete superseded legacy keys."""
        description = self._compute_lease_description(streams)
        if not self._airflow_available():
            return description

        if self._has_active_task_sdk_comms():
            study_var_key = self._get_study_variable_key(study_key)
            payload: dict[str, Any] = {
                "study_key": study_key,
                "streams": streams,
            }
            self._write_variable(study_var_key, payload)
            for legacy_key in legacy_keys_to_delete:
                self._delete_listed_variable_key(legacy_key)
            return description

        _airflow_cas.cas_apply_orm(
            self,
            study_key,
            lambda _resolved_study, _existing: dict(streams),
        )
        return description

    def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
        """Return the high-water mark timestamp for a Study and stream from Airflow Variables."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        payload = self._read_stream_entry(study_key, stream_name)
        return self._parse_timestamp(payload)

    def get_last_status(self, study_key: str, stream_name: str) -> StreamExecutionStatus | None:
        """Return the execution status for a Study and stream from Airflow Variables."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        payload = self._read_stream_entry(study_key, stream_name)
        return self._parse_status(payload)

    def get_sdtm_lineage(self, study_key: str, stream_name: str) -> dict[str, Any]:
        """Return persisted SDTM sidecar lineage and sequence watermarks from Airflow Variables."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        payload = self._read_stream_entry(study_key, stream_name)
        meta = payload.get("metadata") if isinstance(payload, dict) else None
        if not isinstance(meta, dict):
            return {"sdtm_lineage": {}, "sdtm_seq_watermarks": {}}
        raw_lin = meta.get("sdtm_lineage")
        raw_wm = meta.get("sdtm_seq_watermarks")
        return {
            "sdtm_lineage": (
                {k: copy.deepcopy(v) for k, v in raw_lin.items() if v is not None}
                if isinstance(raw_lin, dict)
                else {}
            ),
            "sdtm_seq_watermarks": copy.deepcopy(raw_wm) if isinstance(raw_wm, dict) else {},
        }

    def record_sdtm_lineage(
        self,
        study_key: str,
        stream_name: str,
        lineage_updates: Mapping[str, dict[str, Any] | None] | None = None,
        seq_watermarks: Mapping[str, int] | None = None,
    ) -> None:
        """Persist SDTM sidecar lineage and monotonic sequence watermarks in Airflow Variables."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        if not lineage_updates and not seq_watermarks:
            return
        incoming: dict[str, Any] = {}
        if lineage_updates:
            incoming["sdtm_lineage"] = dict(lineage_updates)
        if seq_watermarks:
            incoming["sdtm_seq_watermarks"] = dict(seq_watermarks)

        def _apply_lineage(
            resolved_study: str,
            streams: dict[str, dict[str, Any]],
        ) -> dict[str, dict[str, Any]]:
            existing = streams.get(stream_name)
            prior_meta = existing.get("metadata") if isinstance(existing, dict) else {}
            merged_meta = _merge_preserved_lineage_metadata(
                prior_meta if isinstance(prior_meta, Mapping) else None,
                incoming,
            )
            if isinstance(existing, dict):
                updated = dict(existing)
                updated["metadata"] = _sanitize_metadata(merged_meta)
                streams[stream_name] = updated
            else:
                streams[stream_name] = self._build_stream_payload(
                    study_key=resolved_study,
                    stream_name=stream_name,
                    timestamp=None,
                    records_processed=0,
                    status=StreamExecutionStatus.SUCCESS,
                    metadata=merged_meta,
                )
            return streams

        if self._has_active_task_sdk_comms():
            resolved_study, streams, legacy_keys = self._load_study_state(study_key)
            _apply_lineage(resolved_study, streams)
            self._save_study_state(
                resolved_study,
                streams,
                legacy_keys_to_delete=legacy_keys,
            )
            return

        _airflow_cas.cas_apply_orm(self, study_key, _apply_lineage)

    def set_last_timestamp(
        self,
        study_key: str,
        stream_name: str,
        timestamp: datetime | None,
        records_processed: int = 0,
        status: StreamExecutionStatus | str = StreamExecutionStatus.SUCCESS,
        error_message: str | None = None,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
        *,
        owner_pid: int | None = None,
        owner_host: str | None = None,
        lease_expires_at: datetime | None = None,
        lease_id: str | None = None,
        _preserve_existing_lineage: bool = True,
    ) -> None:
        """Persist the high-water mark checkpoint for a Study and stream in Airflow Variables."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        validated_status = _coerce_and_validate_status(status)

        def _apply_set(
            resolved_study: str,
            streams: dict[str, dict[str, Any]],
        ) -> dict[str, dict[str, Any]]:
            existing_payload = streams.get(stream_name)
            effective_ts = _normalize_optional_utc(timestamp)

            if not force:
                cur_pid, cur_host, cur_exp, cur_lid = (
                    self._extract_lease_fields(existing_payload)
                    if isinstance(existing_payload, dict)
                    else (None, None, None, None)
                )
                _validate_unforced_set_transition(
                    study_key=study_key,
                    stream_name=stream_name,
                    current_status=self._parse_status(existing_payload),
                    validated_status=validated_status,
                    owner_pid=cur_pid,
                    owner_host=cur_host,
                    lease_expires_at=cur_exp,
                    lease_id=cur_lid,
                )
                effective_ts = _airflow_cas.monotonic_timestamp(
                    _normalize_optional_utc,
                    self._parse_timestamp(existing_payload),
                    effective_ts,
                )

            prior_meta = (
                existing_payload.get("metadata")
                if _preserve_existing_lineage and isinstance(existing_payload, dict)
                else None
            )
            merged_meta = _merge_preserved_lineage_metadata(
                prior_meta if isinstance(prior_meta, Mapping) else None,
                metadata,
            )
            is_running = validated_status == StreamExecutionStatus.RUNNING
            streams[stream_name] = self._build_stream_payload(
                study_key=resolved_study,
                stream_name=stream_name,
                timestamp=effective_ts,
                records_processed=records_processed,
                status=validated_status,
                error_message=error_message,
                metadata=merged_meta,
                owner_pid=owner_pid if is_running else None,
                owner_host=owner_host if is_running else None,
                lease_expires_at=lease_expires_at if is_running else None,
                lease_id=lease_id if is_running else None,
            )
            return streams

        if self._has_active_task_sdk_comms():
            resolved_study, streams, legacy_keys = self._load_study_state(study_key)
            _apply_set(resolved_study, streams)
            self._save_study_state(
                resolved_study,
                streams,
                legacy_keys_to_delete=legacy_keys,
            )
            return

        _airflow_cas.cas_apply_orm(self, study_key, _apply_set)

    @staticmethod
    def _extract_lease_fields(
        raw_entry: dict[str, Any],
    ) -> tuple[int | None, str | None, datetime | None, str | None]:
        """Extract ``(owner_pid, owner_host, lease_expires_at, lease_id)`` from a stream payload."""
        raw_pid = raw_entry.get("owner_pid")
        owner_pid_val = (
            raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        )
        raw_host = raw_entry.get("owner_host")
        owner_host_val = raw_host if isinstance(raw_host, str) else None
        lease_exp_val: datetime | None = None
        with contextlib.suppress(ValueError):
            lease_exp_val = _parse_optional_timestamp(raw_entry.get("lease_expires_at"))
        raw_lid = raw_entry.get("lease_id")
        if not isinstance(raw_lid, str):
            raw_lid = raw_entry.get("lease_token")
        lease_id_val = raw_lid if isinstance(raw_lid, str) else None
        return owner_pid_val, owner_host_val, lease_exp_val, lease_id_val

    @classmethod
    def _entry_has_active_lease(
        cls,
        raw_entry: dict[str, Any] | None,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return True if a raw Airflow stream payload holds an active RUNNING lease."""
        if not isinstance(raw_entry, dict):
            return False
        status = cls._parse_status(raw_entry)
        owner_pid, owner_host, lease_exp, lease_id = cls._extract_lease_fields(raw_entry)
        return _has_active_running_lease(
            status,
            owner_pid,
            owner_host,
            lease_exp,
            lease_id,
            now=now,
        )

    @classmethod
    def _entry_matches_lease(
        cls,
        raw_entry: dict[str, Any] | None,
        *,
        expected_pid: int,
        expected_host: str,
        expected_lease_id: str,
    ) -> bool:
        """Return True if a raw Airflow stream payload matches the expected lease owner."""
        if not isinstance(raw_entry, dict):
            return False
        raw_token = raw_entry.get("lease_token")
        if isinstance(raw_token, str) and raw_token != expected_lease_id:
            return False
        status = cls._parse_status(raw_entry)
        cur_pid, cur_host, _, cur_lid = cls._extract_lease_fields(raw_entry)
        return _matches_lease_owner(
            status=status,
            current_pid=cur_pid,
            current_host=cur_host,
            current_lease_id=cur_lid,
            expected_pid=expected_pid,
            expected_host=expected_host,
            expected_lease_id=expected_lease_id,
        )

    @contextlib.contextmanager
    def transaction(
        self,
        study_key: str,
        stream_name: str,
        fallback_timestamp: datetime | None = None,
        *,
        lease_ttl_seconds: float | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        """Context manager for transactional state tracking backed by Airflow Variables."""
        _validate_study_key(study_key)
        _validate_stream_name(stream_name)
        with _airflow_cas.transact_airflow_streams(
            self,
            study_key,
            (stream_name,),
            fallback_timestamp,
            lease_ttl_seconds=lease_ttl_seconds,
            verify_sdk_on_acquire=True,
        ) as tx_map:
            yield tx_map[stream_name]

    @contextlib.contextmanager
    def batch_transaction(
        self,
        study_key: str,
        stream_names: Sequence[str],
        fallback_timestamp: datetime | None = None,
        *,
        lease_ttl_seconds: float | None = None,
    ) -> Generator[dict[str, dict[str, Any]], None, None]:
        """Context manager for batched transactional tracking across multiple Study streams."""
        _validate_study_key(study_key)
        unique_streams = list(dict.fromkeys(stream_names))
        for stream_name in unique_streams:
            _validate_stream_name(stream_name)
        if not unique_streams:
            yield {}
            return
        with _airflow_cas.transact_airflow_streams(
            self,
            study_key,
            unique_streams,
            fallback_timestamp,
            lease_ttl_seconds=lease_ttl_seconds,
            verify_sdk_on_acquire=False,
        ) as tx_map:
            yield tx_map

    def _ensure_no_active_study_leases(
        self,
        study_key: str,
        streams: Mapping[str, dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> None:
        """Raise InvalidStateTransitionError if any stream in ``streams`` holds an active lease."""
        check_time = datetime.now(UTC) if now is None else now
        for s_name, entry in streams.items():
            if self._entry_has_active_lease(entry, now=check_time):
                raise InvalidStateTransitionError(
                    f"Cannot reset study '{study_key}' while stream '{s_name}' "
                    "holds an active RUNNING lease; pass force=True to override."
                )

    def _delete_study_variables(self, study_key: str, *, force: bool = False) -> bool:
        """Delete the consolidated Study Variable and any legacy per-stream Variables."""
        if not self._airflow_available():
            return False

        study_var_key = self._get_study_variable_key(study_key)
        legacy_prefix = self._study_prefix(study_key)
        raw_study_key = f"{self._root_prefix()}{study_key}"
        raw_legacy_prefix = f"{raw_study_key}:"
        allow_raw_fallback = raw_study_key != study_var_key and ":" not in study_key

        if self._has_active_task_sdk_comms():
            candidates = list(self._list_variable_keys(study_var_key))
            if allow_raw_fallback:
                for extra_key in self._list_variable_keys(raw_study_key):
                    if extra_key not in candidates:
                        candidates.append(extra_key)
            matched = [
                k
                for k in candidates
                if (
                    k == study_var_key
                    or k.startswith(legacy_prefix)
                    or (
                        allow_raw_fallback
                        and (k == raw_study_key or k.startswith(raw_legacy_prefix))
                    )
                )
                and self._key_matches_study(k, study_key)
            ]
            if not matched:
                return False
            if not force:
                now = datetime.now(UTC)
                if study_var_key in matched:
                    consolidated = self._read_variable(study_var_key)
                    if consolidated is not None and self._key_matches_study(
                        study_var_key, study_key, consolidated
                    ):
                        _, streams = self._extract_study_streams(consolidated, study_key)
                        self._ensure_no_active_study_leases(study_key, streams, now=now)
                else:
                    for legacy_key in matched:
                        entry_opt = self._read_variable(legacy_key)
                        if entry_opt is not None and self._key_matches_study(
                            legacy_key, study_key, entry_opt
                        ):
                            parsed = self._parse_variable_key(legacy_key)
                            s_name = (
                                str(entry_opt.get("stream_name"))
                                if isinstance(entry_opt, dict) and entry_opt.get("stream_name")
                                else (parsed[1] if parsed else legacy_key)
                            )
                            self._ensure_no_active_study_leases(
                                study_key,
                                {s_name: entry_opt},
                                now=now,
                            )
            for key in matched:
                self._delete_listed_variable_key(key)
            return True

        try:
            from airflow.models.variable import Variable as ModelVariable
            from airflow.utils.session import create_session
            from sqlalchemy import and_, delete, exists, or_, select
            from sqlalchemy.orm import aliased
        except ImportError:
            return False

        has_orm_desc = hasattr(ModelVariable, "description") and hasattr(ModelVariable, "_val")
        if not force and not has_orm_desc:
            _, streams, _ = self._load_study_state(study_key)
            self._ensure_no_active_study_leases(study_key, streams)

        def _study_key_filter(key_col: Any) -> Any:
            conditions = [
                key_col == study_var_key,
                key_col.startswith(legacy_prefix, autoescape=True),
            ]
            if allow_raw_fallback:
                conditions.extend(
                    [
                        key_col == raw_study_key,
                        key_col.startswith(raw_legacy_prefix, autoescape=True),
                    ]
                )
            return or_(*conditions)

        self._ensure_orm_session()
        with create_session() as session:
            key_match = _study_key_filter(ModelVariable.key)
            if not force and has_orm_desc:
                leased_alias = aliased(ModelVariable)
                has_leased_row = exists(
                    select(1)
                    .select_from(leased_alias)
                    .where(
                        and_(
                            _study_key_filter(leased_alias.key),
                            leased_alias.description.is_not(None),
                            leased_alias.description.startswith(
                                self._LEASE_DESC_PREFIX,
                                autoescape=True,
                            ),
                        )
                    )
                )
                stmt = delete(ModelVariable).where(and_(key_match, ~has_leased_row))
            else:
                stmt = delete(ModelVariable).where(key_match)
            result = session.execute(stmt)
            deleted_rows = int(getattr(result, "rowcount", 0) or 0)

        if deleted_rows > 0:
            with contextlib.suppress(Exception):
                from airflow.sdk import SecretCache

                SecretCache.invalidate_variable(study_var_key)
                if raw_study_key != study_var_key:
                    SecretCache.invalidate_variable(raw_study_key)
            return True

        if not force and has_orm_desc:
            _, streams, legacy_keys = self._load_study_state(study_key)
            if not streams and not legacy_keys:
                return False
            self._ensure_no_active_study_leases(study_key, streams)
            return self._delete_study_variables(study_key, force=True)

        return False

    def delete_entry(
        self,
        study_key: str,
        stream_name: str | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """Delete a Study or specific stream checkpoint from Airflow Variables."""
        _validate_study_key(study_key)
        if stream_name is not None:
            _validate_stream_name(stream_name)
        if stream_name is None:
            return self._delete_study_variables(study_key, force=force)

        if self._has_active_task_sdk_comms():
            resolved_study, streams, legacy_keys = self._load_study_state(study_key)
            if resolved_study != study_key or stream_name not in streams:
                return False

            if not force and self._entry_has_active_lease(streams[stream_name]):
                raise InvalidStateTransitionError(
                    f"Cannot reset stream '{stream_name}' for study '{study_key}' "
                    "while an active RUNNING lease is held; pass force=True to override."
                )

            del streams[stream_name]
            if streams:
                self._save_study_state(
                    resolved_study,
                    streams,
                    legacy_keys_to_delete=legacy_keys,
                )
                return True

            if legacy_keys:
                for key in legacy_keys:
                    if self._key_matches_study(key, study_key):
                        self._delete_listed_variable_key(key)
            else:
                self._delete_listed_variable_key(self._get_study_variable_key(study_key))
            return True

        removed_state = {"removed": False, "empty_after": False}

        def _remove_stream_orm(
            resolved_study: str,
            streams: dict[str, dict[str, Any]],
        ) -> dict[str, dict[str, Any]] | None:
            if resolved_study != study_key or stream_name not in streams:
                removed_state["removed"] = False
                removed_state["empty_after"] = False
                return None
            if not force and self._entry_has_active_lease(streams[stream_name]):
                raise InvalidStateTransitionError(
                    f"Cannot reset stream '{stream_name}' for study '{study_key}' "
                    "while an active RUNNING lease is held; pass force=True to override."
                )
            removed_state["removed"] = True
            del streams[stream_name]
            if not streams:
                removed_state["empty_after"] = True
                return None
            removed_state["empty_after"] = False
            return streams

        _airflow_cas.cas_apply_orm(self, study_key, _remove_stream_orm)
        if not removed_state["removed"]:
            return False
        if removed_state["empty_after"]:
            return self._delete_study_variables(study_key, force=True)
        return True

    def _partition_variable_keys(self, keys: Sequence[str]) -> tuple[list[str], list[str]]:
        """Partition Variable keys into consolidated study keys and non-superseded legacy keys."""
        root_prefix = self._root_prefix()
        study_keys: list[str] = []
        consolidated_encoded_studies: set[str] = set()
        legacy_candidates: list[tuple[str, str]] = []
        for key in keys:
            if not key.startswith(root_prefix):
                continue
            remainder = key[len(root_prefix) :]
            encoded_study, sep, encoded_stream = remainder.partition(":")
            if not sep:
                if encoded_study:
                    study_keys.append(key)
                    consolidated_encoded_studies.add(encoded_study)
            elif encoded_study and encoded_stream:
                legacy_candidates.append((encoded_study, key))
        legacy_keys = [
            key
            for encoded_study, key in legacy_candidates
            if encoded_study not in consolidated_encoded_studies
        ]
        return study_keys, legacy_keys

    def read_state(self) -> LedgerState:
        """Read and validate the full ledger state across all Study checkpoints."""
        state = LedgerState()
        if not self._airflow_available():
            return state

        root_prefix = self._root_prefix()
        consolidated_rows: list[tuple[str, dict[str, Any]]] = []
        legacy_rows: list[tuple[str, dict[str, Any]]] = []

        if self._has_active_task_sdk_comms():
            keys = sorted(self._list_variable_keys(root_prefix))
            study_keys, legacy_keys = self._partition_variable_keys(keys)
            for key in study_keys:
                payload = self._read_variable(key)
                if payload:
                    consolidated_rows.append((key, payload))
            for key in legacy_keys:
                payload = self._read_variable(key)
                if payload:
                    legacy_rows.append((key, payload))
        else:
            try:
                from airflow.models.variable import Variable as ModelVariable
                from sqlalchemy import select
            except ImportError:
                return state

            fetched_by_key: dict[str, dict[str, Any] | None] = {}
            with self._open_orm_read_session() as session:
                rows = session.scalars(
                    select(ModelVariable)
                    .where(ModelVariable.key.startswith(root_prefix, autoescape=True))
                    .order_by(ModelVariable.key)
                ).all()
                for row in rows:
                    fetched_by_key[str(row.key)] = self._deserialize_json_dict(row.val)

            study_keys, legacy_keys = self._partition_variable_keys(list(fetched_by_key))
            consolidated_rows = [
                (key, payload) for key in study_keys if (payload := fetched_by_key[key])
            ]
            legacy_rows = [
                (key, payload) for key in legacy_keys if (payload := fetched_by_key[key])
            ]

        for key, payload in consolidated_rows:
            decoded_study = self._parse_study_variable_key(key)
            if decoded_study is None:
                continue
            s_key, streams_map = self._extract_study_streams(payload, decoded_study)
            for s_name, entry in streams_map.items():
                stream_state = self._payload_to_stream_state(entry)
                if stream_state is not None:
                    study = state.studies.setdefault(s_key, StudyState())
                    study.streams[s_name] = stream_state

        for key, payload in legacy_rows:
            if isinstance(payload.get("streams"), dict):
                continue
            parsed_key = self._parse_variable_key(key)
            raw_s_key = payload.get("study_key") or (parsed_key[0] if parsed_key else None)
            raw_s_name = payload.get("stream_name") or (parsed_key[1] if parsed_key else None)
            if not isinstance(raw_s_key, str) or not isinstance(raw_s_name, str):
                continue
            stream_state = self._payload_to_stream_state(payload)
            if stream_state is not None:
                study = state.studies.setdefault(raw_s_key, StudyState())
                study.streams[raw_s_name] = stream_state

        return state


def get_state_provider(
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
    *,
    profile: str | None = None,
) -> BaseStateProvider:
    """Factory to get the appropriate state provider based on environment."""
    if ledger_path is not None and ledger_path != DEFAULT_LEDGER_PATH:
        return FileStateProvider(ledger_path, profile=profile)
    if "AIRFLOW_CTX_TASK_ID" in os.environ or os.environ.get("USE_AIRFLOW_STATE_PROVIDER") == "1":
        return AirflowStateProvider(profile=profile)
    resolved_path: str | Path = DEFAULT_LEDGER_PATH if ledger_path is None else ledger_path
    if resolved_path == DEFAULT_LEDGER_PATH and "IMEDNET_WORKFLOW_LEDGER_PATH" in os.environ:
        resolved_path = os.environ["IMEDNET_WORKFLOW_LEDGER_PATH"]
    return FileStateProvider(resolved_path, profile=profile)
