"""JSON logging configuration utility."""

import importlib
import json
import logging
import sys
from typing import Any


class _StdlibJsonFormatter(logging.Formatter):
    """Lightweight stdlib JSON log formatter used when python-json-logger is absent."""

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record as a JSON object string."""
        payload: dict[str, Any] = {
            "levelname": record.levelname,
            "name": record.name,
            "message": record.getMessage(),
        }
        for field in ("study_key", "studyKey", "profile", "base_url"):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_json_logging(level: int = logging.INFO) -> None:
    """Configure root logger to emit JSON formatted logs."""
    handler = logging.StreamHandler(sys.stdout)
    formatter: logging.Formatter
    try:  # python-json-logger >= 3.0
        from pythonjsonlogger.json import JsonFormatter

        formatter = JsonFormatter()
    except ModuleNotFoundError:  # pragma: no cover - fallback for older versions
        try:
            legacy_module = importlib.import_module("pythonjsonlogger.jsonlogger")
            legacy_formatter_cls: type[logging.Formatter] = vars(legacy_module)["JsonFormatter"]
            formatter = legacy_formatter_cls()
        except (ModuleNotFoundError, KeyError):
            formatter = _StdlibJsonFormatter()

    handler.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=[handler], force=True)
