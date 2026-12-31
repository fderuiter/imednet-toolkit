"""Unit tests for TUI CLI plugin discovery and fallback behavior."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from imednet.cli import get_parser


def test_tui_subcommand_in_help(capsys):
    """Verify that 'tui' appears in the main CLI help menu."""
    parser = get_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--help"])
    assert exc_info.value.code == 0
    out, _ = capsys.readouterr()
    assert "tui" in out


def test_tui_fallback_when_plugin_missing(monkeypatch, capsys):
    """Verify missing plugin guidance message and exit code 1."""
    monkeypatch.setattr("importlib.metadata.entry_points", lambda **kwargs: [])

    parser = get_parser()
    args = parser.parse_args(["tui"])

    with pytest.raises(SystemExit) as exc_info:
        args.func(args)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "The terminal interface plugin (imednet-tui) is not installed" in err
    assert "how-to/install.html" in err
    assert "pip install" not in err


def test_tui_plugin_registered_and_run(monkeypatch):
    """Verify that when plugin is installed, tui subcommand executes run_tui."""
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    parser = get_parser()
    args = parser.parse_args(["tui"])

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
    ):
        mock_sdk = MagicMock()
        mock_get_sdk.return_value = mock_sdk

        args.func(args)
        mock_run_tui.assert_called_once_with(mock_sdk, force=False)


def test_tui_plugin_high_contrast_flag(monkeypatch):
    """Verify that --high-contrast passes high_contrast=True without mutating os.environ."""
    from imednet import cli as cli_mod
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    env_snapshot = dict(os.environ)

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
    ):
        mock_sdk = MagicMock()
        mock_get_sdk.return_value = mock_sdk

        cli_mod.app(["tui", "--high-contrast"])
        mock_run_tui.assert_called_once_with(mock_sdk, force=False, high_contrast=True)
        assert "IMEDNET_HIGH_CONTRAST" not in os.environ
        assert dict(os.environ) == env_snapshot


def test_tui_plugin_non_interactive_exits(monkeypatch, capsys):
    """Verify that tui subcommand exits with code 1 and prints error in non-interactive terminal."""
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    parser = get_parser()
    args = parser.parse_args(["tui"])

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=False),
        patch(
            "imednet.cli.utils.context.get_sdk",
            side_effect=RuntimeError("SDK credentials missing in headless environment"),
        ) as mock_get_sdk,
    ):
        with pytest.raises(SystemExit) as exc_info:
            args.func(args)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Interactive terminal required" in err
    mock_get_sdk.assert_not_called()


def test_tui_plugin_force_flag_bypasses_guard(monkeypatch):
    """Verify that --force flag runs TUI even when non-interactive."""
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    parser = get_parser()
    args = parser.parse_args(["tui", "--force"])

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=False),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
    ):
        mock_sdk = MagicMock()
        mock_get_sdk.return_value = mock_sdk

        args.func(args)
        mock_run_tui.assert_called_once_with(mock_sdk, force=True)


def test_tui_plugin_study_and_repeatable_batch_options(monkeypatch):
    """Verify --study and repeatable --batch options forward study_key and batch_ids to run_tui."""
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    parser = get_parser()
    args = parser.parse_args(
        [
            "tui",
            "--study",
            "STUDY-ONC-01",
            "--batch",
            "BATCH-101",
            "--batch",
            "BATCH-102,BATCH-103",
            "-b",
            "BATCH-101",
        ]
    )

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
    ):
        mock_sdk = MagicMock()
        mock_get_sdk.return_value = mock_sdk

        args.func(args)
        mock_run_tui.assert_called_once_with(
            mock_sdk,
            force=False,
            study_key="STUDY-ONC-01",
            batch_ids=["BATCH-101", "BATCH-102", "BATCH-103"],
        )


@pytest.mark.parametrize(
    ("cli_argv", "extra_env"),
    [
        (["tui", "--no-interactive"], {}),
        (["--no-interactive", "tui"], {}),
        (["tui", "--no-interactive", "--force"], {}),
        (["--no-interactive", "tui", "--force"], {}),
        (["tui", "--force"], {"IMEDNET_NON_INTERACTIVE": "1"}),
        (["tui", "--force"], {"IMEDNET_NON_INTERACTIVE": "true"}),
        (["tui", "--force"], {"IMEDNET_NON_INTERACTIVE": "YES"}),
    ],
)
def test_tui_no_interactive_exits_with_code_one_even_when_forced(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_argv: list[str],
    extra_env: dict[str, str],
) -> None:
    """Verify --no-interactive and IMEDNET_NON_INTERACTIVE exit with code 1 even with --force."""
    from imednet import cli as cli_mod
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    for key, val in extra_env.items():
        monkeypatch.setenv(key, val)

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
        pytest.raises(SystemExit) as exc_info,
    ):
        cli_mod.app(cli_argv)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "non-interactive" in err.lower()
    mock_run_tui.assert_not_called()
    mock_get_sdk.assert_not_called()


def test_tui_root_high_contrast_and_finally_env_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify root --high-contrast propagates to tui and IMEDNET_HIGH_CONTRAST is restored in finally."""
    from imednet import cli as cli_mod
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)

    def _mutating_run_tui(*_args, **_kwargs):
        os.environ["IMEDNET_HIGH_CONTRAST"] = "1"
        raise RuntimeError("boom inside tui")

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui", side_effect=_mutating_run_tui) as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk", return_value=MagicMock()),
        pytest.raises(SystemExit) as exc_info,
    ):
        cli_mod.app(["--high-contrast", "tui"])

    assert exc_info.value.code == 1
    assert mock_run_tui.call_args.kwargs.get("high_contrast") is True
    assert "IMEDNET_HIGH_CONTRAST" not in os.environ

    # Pre-existing IMEDNET_HIGH_CONTRAST value is restored on exit
    monkeypatch.setenv("IMEDNET_HIGH_CONTRAST", "0")
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui", side_effect=_mutating_run_tui),
        patch("imednet.cli.utils.context.get_sdk", return_value=MagicMock()),
        pytest.raises(SystemExit),
    ):
        cli_mod.app(["--high-contrast", "tui"])
    assert os.environ.get("IMEDNET_HIGH_CONTRAST") == "0"


@pytest.mark.parametrize(
    "cli_argv",
    [
        ["tui", "--study", "../admin"],
        ["tui", "--study", "STUDY/../../etc"],
        ["tui", "--study", "STUDY-1", "--batch", "../secret"],
        ["tui", "--study", "STUDY-1", "--batch", "BATCH-1,BATCH?token=abc"],
    ],
)
def test_tui_rejects_invalid_path_segments_before_sdk_init(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_argv: list[str],
) -> None:
    """Verify imednet tui validates --study and --batch path segments via SPI before SDK init."""
    from imednet import cli as cli_mod
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
        pytest.raises(SystemExit) as exc_info,
    ):
        cli_mod.app(cli_argv)

    assert exc_info.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "Error:" in err
    mock_get_sdk.assert_not_called()
    mock_run_tui.assert_not_called()


def test_tui_positional_study_and_flag_conflict_exits_two(monkeypatch, capsys):
    """Verify tui accepts positional STUDY and exits 2 on conflicting --study-key."""
    from imednet import cli as cli_mod
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
    ):
        cli_mod.app(["tui", "STUDY", "--simulation"])
        assert mock_run_tui.call_count == 1
        assert mock_run_tui.call_args.kwargs["study_key"] == "STUDY"
        assert "IMEDNET_SIMULATION_MODE" not in os.environ

    with pytest.raises(SystemExit) as exc_info:
        cli_mod.app(["tui", "STUDY-A", "--study-key", "STUDY-B"])
    assert exc_info.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "conflicting values provided for study_key" in err


def test_tui_cli_mask_phi_and_no_mask_phi_flags(monkeypatch):
    """Verify tui accepts --mask-phi and --no-mask-phi cleanly and forwards mask_phi=False."""
    from imednet import cli as cli_mod
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
    ):
        mock_sdk = MagicMock()
        mock_get_sdk.return_value = mock_sdk

        cli_mod.app(["tui", "--mask-phi"])
        mock_run_tui.assert_called_once_with(mock_sdk, force=False)

        mock_run_tui.reset_mock()
        cli_mod.app(["tui", "--no-mask-phi"])
        mock_run_tui.assert_called_once_with(mock_sdk, force=False, mask_phi=False)


def test_tui_profile_flag_resolves_profile_and_study_precedence(
    tmp_path,
    monkeypatch,
):
    """Verify --profile resolves profiles.toml, builds profile SDK, and respects study precedence."""
    from imednet.spi.cli import PROFILES_FILE_ENV, SESSION_FILE_ENV, SessionStateStore
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    profiles_path = tmp_path / "profiles.toml"
    profiles_path.write_text(
        """
[profiles.uat]
base_url = "https://uat.imednetapi.com"
environment = "UAT"
auth_mode = "oidc"
default_study = "STUDY-PROFILE-DEFAULT"
simulation = true
""",
        encoding="utf-8",
    )
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(PROFILES_FILE_ENV, str(profiles_path))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

    parser = get_parser()

    # 1. Uses profile.default_study when no session state or --study provided
    args = parser.parse_args(["tui", "--profile", "uat"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet_tui.cli.build_profile_sdk") as mock_build_sdk,
        pytest.warns(DeprecationWarning, match="deprecated"),
    ):
        mock_sdk = MagicMock()
        mock_build_sdk.return_value = mock_sdk
        args.func(args)
        mock_build_sdk.assert_called_once()
        assert mock_run_tui.call_args.kwargs["profile_name"] == "uat"
        assert mock_run_tui.call_args.kwargs["study_key"] == "STUDY-PROFILE-DEFAULT"

    # 2. Persisted session study overrides profile.default_study
    SessionStateStore(session_path).record_active_study("uat", "STUDY-PERSISTED")
    args2 = parser.parse_args(["tui", "--profile", "uat"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet_tui.cli.build_profile_sdk") as mock_build_sdk,
        pytest.warns(DeprecationWarning, match="deprecated"),
    ):
        mock_build_sdk.return_value = MagicMock()
        args2.func(args2)
        assert mock_run_tui.call_args.kwargs["study_key"] == "STUDY-PERSISTED"

    # 3. Explicit --study overrides persisted session study
    args3 = parser.parse_args(["tui", "--profile", "uat", "--study", "STUDY-EXPLICIT"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet_tui.cli.build_profile_sdk") as mock_build_sdk,
        pytest.warns(DeprecationWarning, match="deprecated"),
    ):
        mock_build_sdk.return_value = MagicMock()
        args3.func(args3)
        assert mock_run_tui.call_args.kwargs["study_key"] == "STUDY-EXPLICIT"


def test_tui_unknown_profile_exits_with_code_one(tmp_path, monkeypatch, capsys):
    """Unknown --profile exits with code 1 and prints a clear error."""
    from imednet.spi.cli import PROFILES_FILE_ENV
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing.toml"))

    parser = get_parser()
    args = parser.parse_args(["tui", "--profile", "nonexistent"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        pytest.raises(SystemExit) as exc_info,
    ):
        args.func(args)
    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Profile 'nonexistent' not found" in err


def test_tui_profile_init_error_redacts_custom_env_and_env_file_secrets(
    tmp_path, monkeypatch, capsys
):
    """TUI profile launch errors scrub custom *_env and env_file secrets before writing stderr."""
    from imednet.spi.cli import PROFILES_FILE_ENV
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    uat_env = tmp_path / "uat.env"
    uat_env.write_text(
        "UAT_TUI_API_KEY=tui-envfile-api-secret\n"  # pragma: allowlist secret
        "UAT_TUI_SEC_KEY=tui-envfile-sec-secret\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    profiles_path = tmp_path / "profiles.toml"
    profiles_path.write_text(
        f"""
[profiles.uat]
base_url = "https://uat.imednetapi.com"
environment = "UAT"
auth_mode = "api_key"
env_file = "{uat_env.as_posix()}"
api_key_env = "UAT_TUI_API_KEY"  # pragma: allowlist secret
security_key_env = "UAT_TUI_SEC_KEY"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(PROFILES_FILE_ENV, str(profiles_path))
    monkeypatch.delenv("UAT_TUI_API_KEY", raising=False)
    monkeypatch.delenv("UAT_TUI_SEC_KEY", raising=False)

    parser = get_parser()
    args = parser.parse_args(["tui", "--profile", "uat"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch(
            "imednet.sdk.ImednetSDK",
            side_effect=RuntimeError("init failed: tui-envfile-api-secret tui-envfile-sec-secret"),
        ),
        pytest.warns(DeprecationWarning, match="deprecated"),
        pytest.raises(SystemExit) as exc_info,
    ):
        args.func(args)
    assert exc_info.value.code == 1
    _, stderr = capsys.readouterr()
    assert "tui-envfile-api-secret" not in stderr
    assert "tui-envfile-sec-secret" not in stderr
    assert "********" in stderr


def test_tui_launches_from_cli_managed_config_toml_profile_and_active_profile(
    tmp_path, monkeypatch, capsys
):
    """imednet profile add demo --simulation-mode --study-key DEMO-STUDY --use launches imednet tui."""
    from imednet import cli
    from imednet.profiles import CONFIG_FILE_ENV, PROFILE_ENV
    from imednet.spi.cli import PROFILES_FILE_ENV, SESSION_FILE_ENV, SessionStateStore
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

    # Create profile via core CLI
    cli.app(["profile", "add", "demo", "--simulation-mode", "--study-key", "DEMO-STUDY", "--use"])
    capsys.readouterr()

    # Seed session.json with a stale study and recent batches: config.toml study_key must win,
    # while session.json continues providing recent batch continuity.
    store = SessionStateStore(session_path)
    store.record_active_study("demo", "STALE-SESSION-STUDY")
    store.record_batches("demo", "DEMO-STUDY", ["BATCH-77"])

    parser = get_parser()

    # Verify --profile help text references config.toml and imednet profile add
    tui_help = " ".join(
        parser._subparsers._group_actions[0].choices["tui"].format_help().split()  # type: ignore[union-attr]
    )
    assert "config.toml" in tui_help
    assert "imednet profile add" in tui_help

    # 1. Explicit `imednet tui --profile demo --force`
    args_explicit = parser.parse_args(["tui", "--profile", "demo", "--force"])
    with patch("imednet_tui.app.run_tui") as mock_run_tui:
        args_explicit.func(args_explicit)
        mock_run_tui.assert_called_once()
        sdk_arg = mock_run_tui.call_args.args[0]
        assert sdk_arg.config.simulation_mode is True
        assert mock_run_tui.call_args.kwargs["profile_name"] == "demo"
        assert mock_run_tui.call_args.kwargs["study_key"] == "DEMO-STUDY"
        assert mock_run_tui.call_args.kwargs["batch_ids"] == ["BATCH-77"]

    # 2. Implicit `imednet tui --force` honors active_profile from config.toml
    args_active = parser.parse_args(["tui", "--force"])
    with patch("imednet_tui.app.run_tui") as mock_run_tui:
        args_active.func(args_active)
        mock_run_tui.assert_called_once()
        assert mock_run_tui.call_args.kwargs["profile_name"] == "demo"
        assert mock_run_tui.call_args.kwargs["study_key"] == "DEMO-STUDY"

    # 3. Root-level `imednet --profile demo tui --force` also preserves profile selection
    args_root = parser.parse_args(["--profile", "demo", "tui", "--force"])
    with patch("imednet_tui.app.run_tui") as mock_run_tui:
        args_root.func(args_root)
        mock_run_tui.assert_called_once()
        assert mock_run_tui.call_args.kwargs["profile_name"] == "demo"
        assert mock_run_tui.call_args.kwargs["study_key"] == "DEMO-STUDY"

    _, err = capsys.readouterr()
    assert err == ""


def test_tui_legacy_profiles_toml_fallback_emits_deprecation_notice(tmp_path, monkeypatch, capsys):
    """Legacy IMEDNET_PROFILES_FILE continues to resolve profiles with a deprecation notice."""
    from imednet.profiles import CONFIG_FILE_ENV
    from imednet.spi.cli import PROFILES_FILE_ENV
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    legacy_path = tmp_path / "profiles.toml"
    legacy_path.write_text(
        """
[profiles.legacy_sim]
simulation = true
default_study = "LEGACY-STUDY"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "missing-config.toml"))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(legacy_path))

    parser = get_parser()
    args = parser.parse_args(["tui", "--profile", "legacy_sim", "--force"])
    with (
        pytest.warns(DeprecationWarning, match="deprecated"),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
    ):
        args.func(args)
        mock_run_tui.assert_called_once()
        assert mock_run_tui.call_args.kwargs["profile_name"] == "legacy_sim"
        assert mock_run_tui.call_args.kwargs["study_key"] == "LEGACY-STUDY"

    _, err = capsys.readouterr()
    assert "deprecated" in err.lower()
    assert "imednet profile add" in err


def test_tui_empty_named_profile_ignores_dotenv_and_stale_session_study(
    tmp_path, monkeypatch, capsys
):
    """TUI launch under an empty named profile never inherits .env or stale session studies."""
    from imednet import cli
    from imednet.config import dotenv_fallback_context
    from imednet.profiles import CONFIG_FILE_ENV, PROFILE_ENV
    from imednet.spi.cli import PROFILES_FILE_ENV, SESSION_FILE_ENV, SessionStateStore
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

    cli.app(["profile", "add", "uat", "--simulation-mode", "--study-key", "UAT-STUDY-99"])
    cli.app(["profile", "add", "prod", "--simulation-mode", "--use"])
    capsys.readouterr()

    # Seed stale UAT session entry after switching to prod
    SessionStateStore(session_path).record_active_study("uat", "UAT-STUDY-99")

    parser = get_parser()
    with dotenv_fallback_context({"IMEDNET_STUDY_KEY": "DEV-DOTENV-STUDY"}):
        # 1. Implicit active_profile = "prod" opens without preselecting UAT or .env study
        args_active = parser.parse_args(["tui", "--force"])
        with patch("imednet_tui.app.run_tui") as mock_run_tui:
            args_active.func(args_active)
            mock_run_tui.assert_called_once()
            assert mock_run_tui.call_args.kwargs["profile_name"] == "prod"
            assert "study_key" not in mock_run_tui.call_args.kwargs

        # 2. Explicit --profile prod opens without preselecting UAT or .env study
        args_explicit = parser.parse_args(["tui", "--profile", "prod", "--force"])
        with patch("imednet_tui.app.run_tui") as mock_run_tui:
            args_explicit.func(args_explicit)
            mock_run_tui.assert_called_once()
            assert mock_run_tui.call_args.kwargs["profile_name"] == "prod"
            assert "study_key" not in mock_run_tui.call_args.kwargs

        # 3. Unprofiled TUI launch preserves .env fallback
        monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "empty-config.toml"))
        monkeypatch.setenv(SESSION_FILE_ENV, str(tmp_path / "empty-session.json"))
        args_unprofiled = parser.parse_args(["tui", "--force"])
        with (
            patch("imednet_tui.app.run_tui") as mock_run_tui,
            patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
        ):
            mock_get_sdk.return_value = MagicMock()
            args_unprofiled.func(args_unprofiled)
            mock_run_tui.assert_called_once()
            assert mock_run_tui.call_args.kwargs["study_key"] == "DEV-DOTENV-STUDY"


def test_tui_startup_unlocks_locked_vault_with_masked_prompt_and_clears_on_exit(
    tmp_path, monkeypatch, capsys
):
    """TUI startup detects a locked vault, prompts once via getpass, and clears session on exit."""
    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import (
        CREDENTIAL_BACKEND_ENV,
        VAULT_KEY_ENV,
        VAULT_PASSPHRASE_ENV,
        VAULT_PATH_ENV,
        EncryptedFileCredentialStore,
    )
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile
    from imednet.spi.cli import PROFILES_FILE_ENV, SESSION_FILE_ENV, VaultUnlockSession
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    vault_path = tmp_path / "credentials.enc"
    cfg_path = tmp_path / "config.toml"
    passphrase = "tui-startup-vault-passphrase"  # noqa: S105 # pragma: allowlist secret

    EncryptedFileCredentialStore(
        path=vault_path,
        passphrase=passphrase,
        profile="prod",
    ).set_credentials(
        Credentials(
            api_key="startup-prod-api",  # pragma: allowlist secret
            security_key="startup-prod-sec",  # pragma: allowlist secret
        )
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://api.imednet.com",
            environment="PROD",
            auth_mode="api_key",
        ),
        path=cfg_path,
    )

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv(SESSION_FILE_ENV, str(tmp_path / "session.json"))
    monkeypatch.setenv(CREDENTIAL_BACKEND_ENV, "vault")
    monkeypatch.setenv(VAULT_PATH_ENV, str(vault_path))
    for var in (
        VAULT_PASSPHRASE_ENV,
        VAULT_KEY_ENV,
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    env_snapshot = dict(os.environ)
    observed_session_unlocked: list[bool] = []
    captured_session: list[VaultUnlockSession] = []

    def _fake_run_tui(sdk, **kwargs):
        assert sdk.config.api_key == "startup-prod-api"  # pragma: allowlist secret
        assert sdk.config.security_key == "startup-prod-sec"  # pragma: allowlist secret
        session = kwargs.get("vault_session")
        assert isinstance(session, VaultUnlockSession)
        observed_session_unlocked.append(session.is_unlocked)
        captured_session.append(session)

    parser = get_parser()
    args = parser.parse_args(["tui", "--profile", "prod"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.cli.supports_interactive_stdin", return_value=True),
        patch("imednet_tui.cli.getpass.getpass", return_value=passphrase) as mock_getpass,
        patch("imednet_tui.app.run_tui", side_effect=_fake_run_tui),
    ):
        args.func(args)

    mock_getpass.assert_called_once()
    assert observed_session_unlocked == [True]
    # Vault session must be cleared after run_tui exits
    assert len(captured_session) == 1
    assert captured_session[0].is_unlocked is False
    assert dict(os.environ) == env_snapshot
    assert VAULT_PASSPHRASE_ENV not in os.environ
    _, err = capsys.readouterr()
    assert err == ""


def test_tui_startup_locked_vault_wrong_passphrase_and_non_interactive_fail_closed(
    tmp_path, monkeypatch, capsys
):
    """Wrong passphrase exits cleanly without secret leaks; non-TTY fails closed without prompting."""
    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import (
        CREDENTIAL_BACKEND_ENV,
        VAULT_KEY_ENV,
        VAULT_PASSPHRASE_ENV,
        VAULT_PATH_ENV,
        EncryptedFileCredentialStore,
    )
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile
    from imednet.spi.cli import PROFILES_FILE_ENV
    from imednet_tui.cli import setup_parser

    class DummyEntryPoint:
        name = "tui"

        def load(self):
            return setup_parser

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: (
            [DummyEntryPoint()] if kwargs.get("group") == "imednet.cli_plugins" else []
        ),
    )

    vault_path = tmp_path / "credentials.enc"
    cfg_path = tmp_path / "config.toml"
    EncryptedFileCredentialStore(
        path=vault_path,
        passphrase="real-vault-passphrase",  # noqa: S106 # pragma: allowlist secret
        profile="prod",
    ).set_credentials(
        Credentials(
            api_key="prod-api",  # pragma: allowlist secret
            security_key="prod-sec",  # pragma: allowlist secret
        )
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://api.imednet.com",
            environment="PROD",
            auth_mode="api_key",
        ),
        path=cfg_path,
    )
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv(CREDENTIAL_BACKEND_ENV, "vault")
    monkeypatch.setenv(VAULT_PATH_ENV, str(vault_path))
    for var in (
        VAULT_PASSPHRASE_ENV,
        VAULT_KEY_ENV,
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    parser = get_parser()

    # 1. Wrong passphrase fails with sanitized stderr (never echoing the entered secret)
    bad_secret = "totally-wrong-secret-input"  # noqa: S105 # pragma: allowlist secret
    args_wrong = parser.parse_args(["tui", "--profile", "prod"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.cli.supports_interactive_stdin", return_value=True),
        patch("imednet_tui.cli.getpass.getpass", return_value=bad_secret) as mock_getpass,
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        pytest.raises(SystemExit) as exc_info,
    ):
        args_wrong.func(args_wrong)
    assert exc_info.value.code == 1
    mock_getpass.assert_called_once()
    mock_run_tui.assert_not_called()
    _, err = capsys.readouterr()
    assert "invalid passphrase or key" in err.lower()
    assert bad_secret not in err

    # 2. --force with non-interactive stdin fails closed without calling getpass
    args_forced_non_tty = parser.parse_args(["tui", "--profile", "prod", "--force"])
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=False),
        patch("imednet_tui.cli.supports_interactive_stdin", return_value=False),
        patch("imednet_tui.cli.getpass.getpass") as mock_getpass_non_tty,
        patch("imednet_tui.app.run_tui") as mock_run_tui_non_tty,
        pytest.raises(SystemExit) as exc_info_2,
    ):
        args_forced_non_tty.func(args_forced_non_tty)
    assert exc_info_2.value.code == 1
    mock_getpass_non_tty.assert_not_called()
    mock_run_tui_non_tty.assert_not_called()
    _, err2 = capsys.readouterr()
    assert "interactive tty" in err2.lower()
