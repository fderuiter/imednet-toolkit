"""Unit tests for CLI stderr WARNING handler scoping on imednet.integrations."""

from __future__ import annotations

import argparse
import logging
from unittest.mock import patch

import pytest

from imednet.cli import app


def _make_logging_parser(
    logger_name: str, message: str, *, raise_exit: bool = False
) -> argparse.ArgumentParser:
    """Build a minimal parser whose command emits a WARNING on *logger_name*."""
    parser = argparse.ArgumentParser(prog="imednet")
    parser.add_argument("--high-contrast", action="store_true")

    def _run(_args: argparse.Namespace) -> None:
        logging.getLogger(logger_name).warning(message)
        if raise_exit:
            raise SystemExit(1)

    parser.set_defaults(func=_run)
    return parser


@pytest.mark.parametrize(
    "logger_name",
    [
        "imednet.integrations.sink_base",
        "imednet.integrations.cdisc_export",
        "imednet.integrations.enrichment",
        "imednet.integrations.export",
    ],
)
def test_cli_app_surfaces_integration_warnings_to_stderr_and_cleans_up(
    logger_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """WARNING logs from imednet.integrations.* reach stderr when no external handler exists."""
    integrations_logger = logging.getLogger("imednet.integrations")
    pkg_logger = logging.getLogger("imednet")
    root_logger = logging.getLogger()

    monkeypatch.setattr(integrations_logger, "handlers", [])
    monkeypatch.setattr(pkg_logger, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(root_logger, "handlers", [])

    message = f"warning from {logger_name}"
    parser = _make_logging_parser(logger_name, message)

    with patch("imednet.cli._build_scoped_parser", return_value=parser):
        app([])

    captured = capsys.readouterr()
    assert f"WARNING: {message}" in captured.err
    assert integrations_logger.handlers == []


def test_cli_app_removes_handler_on_system_exit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Temporary handler on imednet.integrations is removed even when command exits non-zero."""
    integrations_logger = logging.getLogger("imednet.integrations")
    pkg_logger = logging.getLogger("imednet")
    root_logger = logging.getLogger()

    monkeypatch.setattr(integrations_logger, "handlers", [])
    monkeypatch.setattr(pkg_logger, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(root_logger, "handlers", [])

    parser = _make_logging_parser(
        "imednet.integrations.cdisc_export",
        "archive unreadable before exit",
        raise_exit=True,
    )

    with (
        patch("imednet.cli._build_scoped_parser", return_value=parser),
        pytest.raises(SystemExit) as exc_info,
    ):
        app([])

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "WARNING: archive unreadable before exit" in captured.err
    assert integrations_logger.handlers == []


@pytest.mark.parametrize("logger_name", ["imednet.drift", "imednet.core.http.monitor"])
def test_cli_app_does_not_surface_non_integration_warnings_by_default(
    logger_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Non-integration SDK loggers remain quiet by default when only NullHandler is on imednet."""
    integrations_logger = logging.getLogger("imednet.integrations")
    pkg_logger = logging.getLogger("imednet")
    root_logger = logging.getLogger()

    monkeypatch.setattr(integrations_logger, "handlers", [])
    monkeypatch.setattr(pkg_logger, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(root_logger, "handlers", [])

    parser = _make_logging_parser(logger_name, f"noisy warning from {logger_name}")

    with patch("imednet.cli._build_scoped_parser", return_value=parser):
        app([])

    captured = capsys.readouterr()
    assert captured.err == ""
    assert integrations_logger.handlers == []


@pytest.mark.parametrize("configured_logger_name", ["imednet.integrations", "imednet", ""])
def test_cli_app_skips_handler_when_external_handler_configured(
    configured_logger_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Do not attach temporary stderr handler if a non-NullHandler exists on integrations, imednet, or root."""
    integrations_logger = logging.getLogger("imednet.integrations")
    pkg_logger = logging.getLogger("imednet")
    root_logger = logging.getLogger()

    monkeypatch.setattr(integrations_logger, "handlers", [])
    monkeypatch.setattr(pkg_logger, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(root_logger, "handlers", [])

    captured_records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_records.append(record)

    external_handler = _ListHandler()
    target_logger = logging.getLogger(configured_logger_name)
    monkeypatch.setattr(target_logger, "handlers", [*target_logger.handlers, external_handler])

    observed_integrations_handlers: list[logging.Handler] = []
    parser = argparse.ArgumentParser(prog="imednet")
    parser.add_argument("--high-contrast", action="store_true")

    def _run(_args: argparse.Namespace) -> None:
        observed_integrations_handlers.extend(integrations_logger.handlers)
        logging.getLogger("imednet.integrations.cdisc_export").warning("handled externally")

    parser.set_defaults(func=_run)

    with patch("imednet.cli._build_scoped_parser", return_value=parser):
        app([])

    captured = capsys.readouterr()
    assert captured.err == ""
    assert any(rec.getMessage() == "handled externally" for rec in captured_records)
    if configured_logger_name == "imednet.integrations":
        assert observed_integrations_handlers == [external_handler]
    else:
        assert observed_integrations_handlers == []


def test_imednet_root_logger_keeps_null_handler() -> None:
    """Library root logger preserves logging.NullHandler() for silent-by-default consumers."""
    pkg_logger = logging.getLogger("imednet")
    assert any(isinstance(handler, logging.NullHandler) for handler in pkg_logger.handlers)
