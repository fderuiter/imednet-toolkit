"""Shared credential-redacting ``__repr__`` helpers for sink configurations."""

from __future__ import annotations

from dataclasses import fields
from reprlib import recursive_repr

from imednet.spi.sink_base import SinkConfig, _redact_uri


@recursive_repr()
def format_uri_sink_config_repr(config: SinkConfig) -> str:
    """Format a dataclass sink config representation with ``uri`` userinfo redacted."""
    parts: list[str] = []
    for f in fields(config):
        if not f.repr:
            continue
        value = getattr(config, f.name)
        if f.name == "uri" and isinstance(value, str):
            value = _redact_uri(value)
        parts.append(f"{f.name}={value!r}")
    return f"{type(config).__qualname__}({', '.join(parts)})"
