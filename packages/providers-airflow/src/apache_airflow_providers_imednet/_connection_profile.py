"""Module-private connection-scoped profile derivation for Airflow hooks and operators."""

from __future__ import annotations

import hashlib
import re

from imednet.spi.sinks import redact_uri
from imednet.spi.utils import (
    redact_sensitive_payload,
    redact_sensitive_text,
    validate_partition_key,
)

DEFAULT_AIRFLOW_CONN_ID = "imednet_default"
_MAX_CONN_PROFILE_LEN = 64


def redact_and_normalize_identifier(raw: str) -> tuple[str, str]:
    """Redact URI/inline secrets and normalize an identifier into safe token characters."""
    redacted = redact_sensitive_text(str(redact_sensitive_payload(redact_uri(raw))))
    cleaned = redacted.replace("***", "").replace("[REDACTED]", "")
    sanitized = re.sub(r"[^A-Za-z0-9_-]+", "_", cleaned).strip("_")
    sanitized = re.sub(r"_+", "_", sanitized)
    return redacted, sanitized


def derive_connection_profile(conn_id: object) -> str | None:
    """Derive a validated, collision-resistant profile from an Airflow connection ID.

    Returns ``None`` when ``conn_id`` is unset, non-string, blank, or ``"imednet_default"`` so
    existing single-connection deployments preserve legacy Airflow Variable keys, default stream
    names, and unprofiled checkpoint keys with zero migration.
    """
    if not isinstance(conn_id, str):
        return None
    stripped = conn_id.strip()
    if not stripped or stripped == DEFAULT_AIRFLOW_CONN_ID:
        return None

    redacted, sanitized = redact_and_normalize_identifier(stripped)
    altered = sanitized != stripped or len(sanitized) > _MAX_CONN_PROFILE_LEN
    if not altered:
        profile = sanitized
    else:
        digest = hashlib.sha256(redacted.encode("utf-8")).hexdigest()[:12]
        if not sanitized:
            profile = f"conn_{digest}"
        else:
            max_base = _MAX_CONN_PROFILE_LEN - len(digest) - 1
            base = sanitized[:max_base].rstrip("_")
            profile = f"{base}_{digest}" if base else f"conn_{digest}"

    validate_partition_key(profile)
    return profile
