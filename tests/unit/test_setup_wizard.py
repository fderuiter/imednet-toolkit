"""Unit tests for the setup wizard environment script and workspace TUI parity."""

import os
import re
import select
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
from scripts.validate_docs import check_packages_registered

WIZARD_SCRIPTS = (
    "setup-imednet-env.sh",
    "setup-ci-live-testing.sh",
    "setup-pypi-oidc.sh",
    "setup-release-please-app.sh",
)


def _get_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _get_setup_wizard_path() -> Path:
    return _get_repo_root() / "scripts" / "wizards" / "setup-imednet-env.sh"


def _extract_stage_content(script_content: str, stage_number: int) -> str:
    pattern = rf"# ── Stage {stage_number}:.*?(?=# ── Stage {stage_number + 1}:|\Z)"
    match = re.search(pattern, script_content, flags=re.DOTALL)
    assert match is not None, f"Stage {stage_number} not found in script content"
    return match.group(0)


def test_setup_wizard_contains_all_packages() -> None:
    """Verify scripts/wizards/setup-imednet-env.sh contains the --all-packages flag."""
    wizard_path = _get_setup_wizard_path()
    assert wizard_path.is_file(), f"Wizard script not found at {wizard_path}"

    content = wizard_path.read_text(encoding="utf-8")
    assert "--all-packages" in content, "setup-imednet-env.sh does not contain '--all-packages'"


def test_setup_wizard_stage3_uv_sync_invocations_use_all_packages() -> None:
    """Assert that every uv sync invocation and prompt in Stage 3 includes the --all-packages option."""
    wizard_path = _get_setup_wizard_path()
    content = wizard_path.read_text(encoding="utf-8")
    stage3_content = _extract_stage_content(content, 3)

    # Find all lines mentioning 'uv sync' in Stage 3
    uv_sync_lines = [line.strip() for line in stage3_content.splitlines() if "uv sync" in line]
    assert len(uv_sync_lines) >= 4, (
        f"Expected at least 4 'uv sync' references in Stage 3, found {len(uv_sync_lines)}"
    )

    for line in uv_sync_lines:
        assert "--all-packages" in line, (
            f"Stage 3 line mentions 'uv sync' without '--all-packages': {line}"
        )


def test_setup_wizard_stage3_commands_and_messages() -> None:
    """Verify that Stage 3 prompt, execution, warnings, and skip message use the full flag set."""
    wizard_path = _get_setup_wizard_path()
    content = wizard_path.read_text(encoding="utf-8")
    stage3_content = _extract_stage_content(content, 3)

    expected_cmd = "uv sync --locked --all-packages --all-extras"

    assert f'confirm "Run \'{expected_cmd}\' now?"' in stage3_content
    assert f'say "Running \'{expected_cmd}\'..."' in stage3_content
    assert f"if {expected_cmd}; then" in stage3_content
    assert (
        f"warn \"uv sync encountered issues. You can re-run '{expected_cmd}' later.\""
        in stage3_content
    )
    assert (
        f"warn \"uv is not available. Please install uv and run '{expected_cmd}'.\""
        in stage3_content
    )
    assert f"say \"Skipping dependency sync. Run '{expected_cmd}' when ready.\"" in stage3_content
    assert "all 5 packages" in stage3_content
    assert "all 4 packages" not in stage3_content


def test_setup_wizard_stage3_package_count_matches_monorepo() -> None:
    """Verify Stage 3 package count matches the actual number of workspace packages."""
    repo_root = _get_repo_root()
    package_manifests = list((repo_root / "packages").glob("*/pyproject.toml"))
    wizard_content = _get_setup_wizard_path().read_text(encoding="utf-8")
    stage3_content = _extract_stage_content(wizard_content, 3)

    assert len(package_manifests) == 5
    assert f"all {len(package_manifests)} packages" in stage3_content


def test_workspace_manifest_and_readme_include_tui() -> None:
    """Verify root pyproject.toml, uv.lock, and README.md synchronize imednet-tui."""
    repo_root = _get_repo_root()
    pyproject_data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    root_deps = pyproject_data["project"]["dependencies"]
    uv_sources = pyproject_data["tool"]["uv"]["sources"]
    assert "apache-airflow-providers-imednet" in root_deps
    assert "imednet-tui" in root_deps
    assert "imednet-tui" in uv_sources

    uv_lock_data = tomllib.loads((repo_root / "uv.lock").read_text(encoding="utf-8"))
    workspace_pkgs = [
        pkg for pkg in uv_lock_data.get("package", []) if pkg.get("name") == "imednet-workspace"
    ]
    assert len(workspace_pkgs) == 1
    locked_dep_names = {dep["name"] for dep in workspace_pkgs[0].get("dependencies", [])}
    assert "apache-airflow-providers-imednet" in locked_dep_names
    assert "imednet-tui" in locked_dep_names

    readme_content = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "imednet-tui" in readme_content
    assert "./packages/plugins-tui" in readme_content
    assert 'pip install "imednet[tui]"' not in readme_content
    source_install = readme_content.split("### Install from source", 1)[1].split("<details>", 1)[0]
    assert "tui]" in source_install
    assert "./packages/plugins-tui" in source_install
    bootstrap_section_match = re.search(
        r"<summary>Bootstrap the full 5-package contributor workspace</summary>.*?</details>",
        readme_content,
        flags=re.DOTALL,
    )
    assert bootstrap_section_match is not None, (
        "Contributor bootstrap section missing from README.md"
    )
    assert "uv sync --locked --all-packages --all-extras" in bootstrap_section_match.group(0)
    assert "uv sync --extra dev --extra docs" not in readme_content
    assert "uv sync --all-packages --extra dev --extra docs" not in readme_content


def test_validate_docs_packages_registered_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify scripts/validate_docs.py check_packages_registered validates workspace TUI parity."""
    monkeypatch.chdir(_get_repo_root())
    assert check_packages_registered() is False


def test_adr_0005_and_0007_reflect_shipped_tui_and_grid() -> None:
    """Verify ADR 0005 and ADR 0007 match shipped imednet-tui and InteractiveDataGrid behavior."""
    repo_root = _get_repo_root()
    adr_0005 = (
        repo_root / "docs" / "adr" / "0005-authentication-and-credential-capabilities.md"
    ).read_text(encoding="utf-8")
    assert "imednet-tui" in adr_0005
    assert "load_config" in adr_0005
    assert "@with_sdk" in adr_0005
    assert "no MCP client" in adr_0005
    assert "No TUI/MCP is currently shipped" not in adr_0005

    adr_0007 = (
        repo_root / "docs" / "adr" / "0007-cli-framework-and-output-contracts.md"
    ).read_text(encoding="utf-8")
    assert "imednet.cli_plugins" in adr_0007
    assert "InteractiveDataGrid" in adr_0007
    assert "IMEDNET_NON_INTERACTIVE=1" in adr_0007


def test_build_form_payload_no_args_shows_help_and_tui_guidance() -> None:
    """Verify examples/build_form_payload.py prints Form Builder usage and directs browsing to imednet tui."""
    repo_root = _get_repo_root()
    script_path = repo_root / "examples" / "build_form_payload.py"
    result = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    combined_output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "TUI mode has been removed" not in combined_output
    assert "Form Builder" in combined_output
    assert "imednet tui" in combined_output
    assert "--preset" in combined_output
    assert "--form-id" in combined_output


def test_setup_wizard_stage6_recovery_guidance_mentions_all_packages() -> None:
    """Verify Stage 6 SDK verification recovery guidance mentions --all-packages."""
    wizard_path = _get_setup_wizard_path()
    content = wizard_path.read_text(encoding="utf-8")
    stage6_content = _extract_stage_content(content, 6)

    # In Stage 6, when python check via uv fails, uv sync recovery instruction must include canonical flags
    assert "uv sync --locked --all-packages --all-extras" in stage6_content


def test_setup_wizard_stage1_enforces_supported_python_range() -> None:
    """Verify Stage 1 enforces Python >=3.12,<3.15 (3.12, 3.13, 3.14 only)."""
    wizard_path = _get_setup_wizard_path()
    content = wizard_path.read_text(encoding="utf-8")
    stage1_content = _extract_stage_content(content, 1)

    assert "3.11" not in stage1_content
    assert "not ((3, 12) <= sys.version_info[:2] < (3, 15))" in stage1_content
    assert ">=3.12,<3.15" in stage1_content

    for major_minor, expected_ok in (
        ((3, 11), False),
        ((3, 12), True),
        ((3, 13), True),
        ((3, 14), True),
        ((3, 15), False),
    ):
        assert ((3, 12) <= major_minor < (3, 15)) is expected_ok


def test_setup_wizard_bash_syntax() -> None:
    """Verify all four wizard scripts pass bash syntax validation and guard _clear()."""
    wizards_dir = _get_repo_root() / "scripts" / "wizards"
    found_scripts = sorted(p.name for p in wizards_dir.glob("*.sh"))
    assert found_scripts == sorted(WIZARD_SCRIPTS)

    for script_name in WIZARD_SCRIPTS:
        wizard_path = wizards_dir / script_name
        result = subprocess.run(
            ["bash", "-n", str(wizard_path)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"Bash syntax check failed for {script_name}: {result.stderr}"
        )

        content = wizard_path.read_text(encoding="utf-8")
        assert '[[ -n "${TERM:-}" ]]' in content, f"{script_name} does not guard TERM in _clear()"
        assert "tput clear 2>/dev/null" in content, (
            f"{script_name} does not guard tput clear return code in _clear()"
        )


def test_setup_wizard_hardening_permissions_oidc_cleanup_and_safe_env_load(
    tmp_path: Path,
) -> None:
    """Verify setup-imednet-env.sh enforces 0600, removes stale OIDC token, and avoids shell execution."""
    wizard_path = _get_setup_wizard_path()
    content = wizard_path.read_text(encoding="utf-8")

    # Static checks on wizard script
    assert "chmod 600" in content
    assert "delete_env IMEDNET_OIDC_TOKEN" in content
    assert 'source "$ENV_FILE"' not in content
    assert 'load_env_file "$ENV_FILE"' in content

    # Extract library functions (everything before TOTAL_STAGES=6) and run them in bash
    lib_code = content.split("TOTAL_STAGES=6", maxsplit=1)[0]
    env_file = tmp_path / ".env"
    pwn_marker = tmp_path / "pwned"

    bash_harness = f"""
{lib_code}
ENV_FILE={str(env_file)!r}
write_env IMEDNET_OIDC_TOKEN "stale-oidc-token"
write_env IMEDNET_API_KEY "my api key with spaces"
write_env IMEDNET_METACHAR '$(touch {pwn_marker});echo_literal'
delete_env IMEDNET_OIDC_TOKEN
load_env_file "$ENV_FILE"
printf 'API=%s\\n' "$IMEDNET_API_KEY"
printf 'META=%s\\n' "$IMEDNET_METACHAR"
printf 'OIDC=%s\\n' "${{IMEDNET_OIDC_TOKEN:-UNSET}}"
"""
    res = subprocess.run(
        ["bash", "-c", bash_harness],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert not pwn_marker.exists(), "Shell metacharacter in .env was executed!"
    assert "API=my api key with spaces" in res.stdout
    assert f"META=$(touch {pwn_marker});echo_literal" in res.stdout
    assert "OIDC=UNSET" in res.stdout
    assert "IMEDNET_OIDC_TOKEN" not in env_file.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # Verify .env.example includes permission & auth login guidance
    env_example = (_get_repo_root() / ".env.example").read_text(encoding="utf-8")
    assert "chmod 600" in env_example
    assert "imednet auth login" in env_example


def _read_pty_until(
    master_fd: int,
    marker: str,
    *,
    timeout: float = 15.0,
    buf: str = "",
) -> str:
    """Read from a POSIX PTY master fd until *marker* appears or *timeout* elapses."""
    deadline = time.monotonic() + timeout
    while marker not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for {marker!r} in PTY output:\n{buf}")
        ready, _, _ = select.select([master_fd], [], [], min(0.2, remaining))
        if not ready:
            continue
        try:
            chunk = os.read(master_fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk.decode("utf-8", errors="replace")
    assert marker in buf, f"PTY closed before seeing {marker!r}. Output:\n{buf}"
    return buf


def _drain_pty(master_fd: int, *, timeout: float = 10.0, buf: str = "") -> str:
    """Read remaining output from a POSIX PTY master fd until EOF or *timeout*."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select([master_fd], [], [], min(0.2, remaining))
        if not ready:
            continue
        try:
            chunk = os.read(master_fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk.decode("utf-8", errors="replace")
    return buf


def _spawn_wizard_in_pty(
    script_path: Path,
    *,
    env: dict[str, str],
    cwd: Path,
) -> tuple[subprocess.Popen[bytes], int]:
    """Spawn a wizard Bash script attached to a fresh POSIX PTY."""
    import pty

    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            ["bash", str(script_path)],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            cwd=cwd,
            close_fds=True,
        )
    except Exception:
        os.close(master_fd)
        raise
    finally:
        os.close(slave_fd)
    return proc, master_fd


def _cleanup_pty_proc(proc: subprocess.Popen[bytes], master_fd: int) -> None:
    """Terminate a PTY subprocess if still alive and close its master fd."""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass


def _make_executable_shim(bin_dir: Path, name: str, script_body: str) -> Path:
    """Write an executable POSIX shell shim script into *bin_dir*."""
    shim = bin_dir / name
    shim.write_text(script_body, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
@pytest.mark.parametrize("script_name", WIZARD_SCRIPTS)
def test_setup_wizards_clear_handles_unset_term_in_pty(
    tmp_path: Path,
    script_name: str,
) -> None:
    """All four wizards reach the banner prompt in a PTY when TERM is unset."""
    wizard_path = _get_repo_root() / "scripts" / "wizards" / script_name
    env = dict(os.environ)
    env.pop("TERM", None)
    env.pop("IMEDNET_NON_INTERACTIVE", None)
    env["ENV_FILE"] = str(tmp_path / ".env")

    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _read_pty_until(master_fd, "Ready to start?", timeout=15.0)
        assert "tput:" not in output
        assert proc.poll() is None
    finally:
        _cleanup_pty_proc(proc, master_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_stage1_uv_absent_and_windows_env_unset_in_pty(tmp_path: Path) -> None:
    """Stage 1 completes cleanly in a PTY when uv is absent and APPDATA/USER/TERM are unset."""
    wizard_path = _get_setup_wizard_path()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)

    base_path_parts = [str(fake_bin)]
    for sys_dir in ("/usr/bin", "/bin"):
        if Path(sys_dir).is_dir() and not (Path(sys_dir) / "uv").exists():
            base_path_parts.append(sys_dir)
    test_path = os.pathsep.join(base_path_parts)
    if shutil.which("uv", path=test_path) is not None:
        pytest.skip("uv is installed in /usr/bin or /bin on this runner")

    empty_home = tmp_path / "home"
    empty_home.mkdir()

    env = {
        "PATH": test_path,
        "HOME": str(empty_home),
        "ENV_FILE": str(tmp_path / ".env"),
    }

    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _read_pty_until(master_fd, "Ready to start?", timeout=15.0)
        os.write(master_fd, b"\n")
        output = _read_pty_until(master_fd, "Install uv now via pip?", timeout=15.0, buf=output)
        os.write(master_fd, b"n\n")
        output = _read_pty_until(
            master_fd,
            "Press Enter to proceed to encoding configuration...",
            timeout=15.0,
            buf=output,
        )
        assert "unbound variable" not in output
        assert "tput:" not in output
        assert proc.poll() is None
    finally:
        _cleanup_pty_proc(proc, master_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_offline_simulation_flow_stages_1_to_6_in_pty(tmp_path: Path) -> None:
    """Completing Stages 1-6 in Offline Simulation Mode writes expected .env and Stage 6 output."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "python" ]]; then
  shift 2
  exec "{sys.executable}" "$@"
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "imednet" ]]; then
  exit 0
fi
exit 0
""",
    )

    env = dict(os.environ)
    env.pop("IMEDNET_NON_INTERACTIVE", None)
    env.pop("IMEDNET_BASE_URL", None)
    env.pop("IMEDNET_API_KEY", None)
    env.pop("IMEDNET_SECURITY_KEY", None)
    env.pop("IMEDNET_OIDC_TOKEN", None)
    env.pop("IMEDNET_STUDY_KEY", None)
    env.pop("IMEDNET_SIMULATION_MODE", None)
    env["TERM"] = "xterm-256color"
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
    env["ENV_FILE"] = str(env_file)

    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _read_pty_until(master_fd, "Ready to start?", timeout=15.0)
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Press Enter to proceed to encoding configuration...",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Press Enter to proceed to workspace dependency sync...",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Run 'uv sync --locked --all-packages --all-extras' now?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Press Enter to proceed to EDC credentials configuration...",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"3\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY [press Enter for DEMO-STUDY]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Allow write/mutation operations during tests (IMEDNET_ALLOW_MUTATION=1)?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Enable strict schema validation (IMEDNET_STRICT_MODE=1)?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Press Enter to finish setup...",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _drain_pty(master_fd, timeout=10.0, buf=output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    env_contents = env_file.read_text(encoding="utf-8")
    assert "IMEDNET_SIMULATION_MODE=true" in env_contents
    assert "IMEDNET_STUDY_KEY=DEMO-STUDY" in env_contents
    assert "IMEDNET_BASE_URL=https://edc.prod.imednetapi.com" not in env_contents
    assert "IMEDNET_BASE_URL=" not in env_contents

    assert "EDC portal" not in output
    assert "DEMO-STUDY" in output
    assert "offline simulation" in output
    assert "Simulation: True" in output
    assert "hatch run verify" in output
    assert "hatch run docs" in output
    assert "hatch run lint:audit" in output
    assert "uv run --with pip-audit pip-audit -s osv" not in output


def _clean_wizard_env(tmp_path: Path, fake_bin: Path, env_file: Path) -> dict[str, str]:
    """Return an isolated environment for PTY runs of setup-imednet-env.sh."""
    env = dict(os.environ)
    for var in (
        "IMEDNET_NON_INTERACTIVE",
        "IMEDNET_BASE_URL",
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_STUDY_KEY",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_VAULT_PASSPHRASE",
        "IMEDNET_VAULT_KEY",
        "IMEDNET_PROFILE",
        "IMEDNET_CONFIG_FILE",
        "IMEDNET_CREDENTIAL_BACKEND",
        "IMEDNET_VAULT_PATH",
    ):
        env.pop(var, None)
    env["TERM"] = "xterm-256color"
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
    env["ENV_FILE"] = str(env_file)
    return env


def _advance_wizard_stages_1_to_3(master_fd: int) -> str:
    """Advance setup-imednet-env.sh through Banner and Stages 1-3 (skipping uv sync)."""
    output = _read_pty_until(master_fd, "Ready to start?", timeout=15.0)
    os.write(master_fd, b"\n")

    output = _read_pty_until(
        master_fd,
        "Press Enter to proceed to encoding configuration...",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"\n")

    output = _read_pty_until(
        master_fd,
        "Press Enter to proceed to workspace dependency sync...",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"\n")

    output = _read_pty_until(
        master_fd,
        "Run 'uv sync --locked --all-packages --all-extras' now?",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"n\n")

    output = _read_pty_until(
        master_fd,
        "Press Enter to proceed to EDC credentials configuration...",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"\n")
    return output


def _finish_wizard_guardrails_and_stage6(master_fd: int, output: str) -> str:
    """Answer Stage 5 guardrails (no/no) and Stage 6 finish prompt, then drain PTY."""
    output = _read_pty_until(
        master_fd,
        "Allow write/mutation operations during tests (IMEDNET_ALLOW_MUTATION=1)?",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"n\n")

    output = _read_pty_until(
        master_fd,
        "Enable strict schema validation (IMEDNET_STRICT_MODE=1)?",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"n\n")

    output = _read_pty_until(
        master_fd,
        "Press Enter to finish setup...",
        timeout=15.0,
        buf=output,
    )
    os.write(master_fd, b"\n")
    return _drain_pty(master_fd, timeout=10.0, buf=output)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_secure_auth_login_and_named_profile_in_pty(tmp_path: Path) -> None:
    """Live mode creates named profile before imednet auth login --profile and cleans stale .env keys."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "IMEDNET_API_KEY=stale-api-val",  # pragma: allowlist secret
                "IMEDNET_SECURITY_KEY=stale-sec-val",  # pragma: allowlist secret
                "IMEDNET_OIDC_TOKEN=stale-oidc-val",  # pragma: allowlist secret
                "IMEDNET_BASE_URL=https://stale.example.com",
                "IMEDNET_STUDY_KEY=STALE-STUDY",
                "",
            ]
        ),
        encoding="utf-8",
    )
    call_log = tmp_path / "imednet_calls.log"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "imednet" ]]; then
  shift 2
  printf '%s\\n' "$*" >> "{call_log}"
  if [[ "${{1:-}}" == "auth" && "${{2:-}}" == "status" ]]; then
    echo "Active credential source: keyring (api-key)"
    echo "Active profile:           uat"
    echo "Persistent backend:       keyring (configured)"
  fi
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "python" ]]; then
  echo "  ✓ Config loaded successfully. Mode: live (https://edc.uat.imednetapi.com) | Simulation: False | Default study: STUDY-UAT"
  exit 0
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"https://edc.uat.imednetapi.com\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"STUDY-UAT\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"y\n")

        output = _read_pty_until(
            master_fd,
            "Enter profile name [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"uat\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    calls = call_log.read_text(encoding="utf-8").splitlines()
    expected_profile_add = (
        "profile add uat --base-url https://edc.uat.imednetapi.com "
        "--auth-mode api-key --use --study-key STUDY-UAT"
    )
    expected_auth_login = "auth login --profile uat --auth-mode api-key"
    assert expected_profile_add in calls
    assert expected_auth_login in calls
    assert calls.index(expected_profile_add) < calls.index(expected_auth_login)
    assert "auth status" in calls
    for call in calls:
        assert "--api-key" not in call
        assert "--security-key" not in call
        assert "--oidc-token" not in call

    env_contents = env_file.read_text(encoding="utf-8")
    assert "IMEDNET_SIMULATION_MODE=false" in env_contents
    assert "IMEDNET_API_KEY=" not in env_contents
    assert "IMEDNET_SECURITY_KEY=" not in env_contents
    assert "IMEDNET_OIDC_TOKEN=" not in env_contents
    assert "IMEDNET_BASE_URL=" not in env_contents
    assert "IMEDNET_STUDY_KEY=" not in env_contents

    assert "Active credential source: keyring (api-key)" in output
    assert "Active profile:           uat" in output
    assert "uv run imednet auth status" in output
    assert "uv run imednet auth login" in output
    assert "uv run imednet profile list" in output


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_auth_login_failure_offers_dotenv_fallback_in_pty(tmp_path: Path) -> None:
    """When imednet auth login fails, the wizard warns and offers the .env (0600) fallback."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${1:-}" == "run" && "${2:-}" == "imednet" && "${3:-}" == "auth" && "${4:-}" == "login" ]]; then
  echo "Configuration Error: No persistent credential backend is available." >&2
  exit 1
fi
if [[ "${1:-}" == "run" && "${2:-}" == "python" ]]; then
  echo "  ✓ Config loaded successfully. Mode: live (https://edc.prod.imednetapi.com) | Simulation: False | Default study: STUDY-FALLBACK"
  exit 0
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"STUDY-FALLBACK\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Fall back to storing credentials in",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"y\n")

        output = _read_pty_until(
            master_fd,
            "Paste your IMEDNET_API_KEY:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"fallback-api-val\n")

        output = _read_pty_until(
            master_fd,
            "Paste your IMEDNET_SECURITY_KEY:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"fallback-sec-val\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    assert "Could not store credentials via 'imednet auth login'" in output
    env_contents = env_file.read_text(encoding="utf-8")
    assert "IMEDNET_BASE_URL=https://edc.prod.imednetapi.com" in env_contents
    assert "IMEDNET_API_KEY=fallback-api-val" in env_contents  # pragma: allowlist secret
    assert "IMEDNET_SECURITY_KEY=fallback-sec-val" in env_contents  # pragma: allowlist secret
    assert "IMEDNET_STUDY_KEY=STUDY-FALLBACK" in env_contents
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_explicit_dotenv_fallback_oidc_in_pty(tmp_path: Path) -> None:
    """Explicit option 2 stores OIDC token in .env (0600) and skips imednet auth login."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "IMEDNET_API_KEY=old-api\nIMEDNET_SECURITY_KEY=old-sec\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    call_log = tmp_path / "imednet_calls.log"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "imednet" ]]; then
  shift 2
  printf '%s\\n' "$*" >> "{call_log}"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "python" ]]; then
  echo "  ✓ Config loaded successfully. Mode: live (https://edc.prod.imednetapi.com) | Simulation: False | Default study: STUDY-OIDC"
  exit 0
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"2\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"STUDY-OIDC\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"2\n")

        output = _read_pty_until(
            master_fd,
            "Paste your IMEDNET_OIDC_TOKEN:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"oidc-bearer-val\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    calls = call_log.read_text(encoding="utf-8").splitlines() if call_log.exists() else []
    assert not any(call.startswith("auth login") for call in calls)

    env_contents = env_file.read_text(encoding="utf-8")
    assert "IMEDNET_OIDC_TOKEN=oidc-bearer-val" in env_contents  # pragma: allowlist secret
    assert "IMEDNET_API_KEY=" not in env_contents
    assert "IMEDNET_SECURITY_KEY=" not in env_contents
    assert "IMEDNET_STUDY_KEY=STUDY-OIDC" in env_contents
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_stage6_handles_locked_vault_gracefully_in_pty(tmp_path: Path) -> None:
    """Stage 6 treats a locked encrypted vault reported by auth status as valid verification."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${1:-}" == "run" && "${2:-}" == "imednet" && "${3:-}" == "auth" && "${4:-}" == "status" ]]; then
  echo "Active credential source: none (unconfigured)"
  echo "Persistent backend:       vault (locked)"
  echo "Encrypted vault ready:    yes (/tmp/credentials.enc)"
  exit 0
fi
if [[ "${1:-}" == "run" && "${2:-}" == "python" ]]; then
  echo "ConfigurationError: Encrypted vault is locked" >&2
  exit 1
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"2\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    assert "Persistent backend:       vault (locked)" in output
    assert "Encrypted credential vault is configured (locked)" in output
    assert "Could not verify SDK config via uv" not in output


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_named_profile_dotenv_fallback_passes_env_file_in_pty(tmp_path: Path) -> None:
    """When named-profile auth login fails and falls back to .env, profile add receives --env-file."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"
    call_log = tmp_path / "imednet_calls.log"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "imednet" ]]; then
  shift 2
  printf '%s\\n' "$*" >> "{call_log}"
  if [[ "${{1:-}}" == "auth" && "${{2:-}}" == "login" ]]; then
    echo "Configuration Error: No persistent credential backend is available." >&2
    exit 1
  fi
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "python" ]]; then
  echo "  ✓ Config loaded successfully. Mode: live (https://edc.stage.imednetapi.com) | Simulation: False | Default study: STUDY-STAGE"
  exit 0
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"https://edc.stage.imednetapi.com\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"STUDY-STAGE\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"y\n")

        output = _read_pty_until(
            master_fd,
            "Enter profile name [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"staging\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Fall back to storing credentials in",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"y\n")

        output = _read_pty_until(
            master_fd,
            "Paste your IMEDNET_API_KEY:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"stage-api-val\n")

        output = _read_pty_until(
            master_fd,
            "Paste your IMEDNET_SECURITY_KEY:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"stage-sec-val\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    calls = call_log.read_text(encoding="utf-8").splitlines()
    expected_initial_add = (
        "profile add staging --base-url https://edc.stage.imednetapi.com "
        "--auth-mode api-key --use --study-key STUDY-STAGE"
    )
    expected_login = "auth login --profile staging --auth-mode api-key"
    expected_fallback_add = (
        f"profile add staging --base-url https://edc.stage.imednetapi.com "
        f"--auth-mode api-key --use --study-key STUDY-STAGE --env-file {env_file}"
    )
    assert expected_initial_add in calls
    assert expected_login in calls
    assert expected_fallback_add in calls
    assert calls.index(expected_initial_add) < calls.index(expected_login)
    assert calls.index(expected_login) < calls.index(expected_fallback_add)
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_declined_named_profile_warns_and_clears_active_profile_in_pty(
    tmp_path: Path,
) -> None:
    """Declining a named profile while another is active warns and offers imednet profile clear."""
    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"
    call_log = tmp_path / "imednet_calls.log"
    cleared_flag = tmp_path / "profile_cleared"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "imednet" ]]; then
  shift 2
  printf '%s\\n' "$*" >> "{call_log}"
  if [[ "${{1:-}}" == "profile" && "${{2:-}}" == "clear" ]]; then
    touch "{cleared_flag}"
    echo "Cleared active profile 'prod'. No profile is currently active."
    exit 0
  fi
  if [[ "${{1:-}}" == "auth" && "${{2:-}}" == "status" ]]; then
    echo "Active credential source: vault (api-key)"
    if [[ ! -f "{cleared_flag}" ]]; then
      echo "Active profile:           prod"
    fi
    echo "Persistent backend:       vault (configured)"
    exit 0
  fi
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "python" ]]; then
  echo "  ✓ Config loaded successfully. Mode: live (https://edc.prod.imednetapi.com) | Simulation: False | Default study: dynamic"
  exit 0
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"n\n")

        output = _read_pty_until(
            master_fd,
            "Clear active profile 'prod' with 'imednet profile clear' first?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"y\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    assert "Active profile 'prod' is currently selected." in output
    calls = call_log.read_text(encoding="utf-8").splitlines()
    assert "profile clear" in calls
    assert "auth login --auth-mode api-key" in calls
    assert calls.index("profile clear") < calls.index("auth login --auth-mode api-key")
    assert not any("--profile" in call for call in calls)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty is not available on Windows")
def test_setup_wizard_real_cli_named_profile_encrypted_vault_end_to_end_in_pty(
    tmp_path: Path,
) -> None:
    """Real imednet CLI + EncryptedFileCredentialStore + config.toml verifies Stage 6 end-to-end."""
    cryptography_fernet = pytest.importorskip("cryptography.fernet")
    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    wizard_path = _get_setup_wizard_path()
    env_file = tmp_path / ".env"
    config_file = tmp_path / "config.toml"
    vault_path = tmp_path / "credentials.enc"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    vault_key = cryptography_fernet.Fernet.generate_key().decode("ascii")

    # Pre-seed an existing active 'prod' profile with its own vault credentials.
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            study_key="STUDY-PROD",
            auth_mode="api-key",
        ),
        activate=True,
        path=config_file,
    )
    prod_store = EncryptedFileCredentialStore(path=vault_path, key=vault_key, profile="prod")
    prod_store.set_credentials(
        Credentials(
            api_key="prod-api-original",  # pragma: allowlist secret
            security_key="prod-sec-original",  # pragma: allowlist secret
        )
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)
    _make_executable_shim(
        fake_bin,
        "uv",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "uv 0.0.0-test"
  exit 0
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "imednet" ]]; then
  shift 2
  exec "{sys.executable}" -m imednet.cli "$@"
fi
if [[ "${{1:-}}" == "run" && "${{2:-}}" == "python" ]]; then
  shift 2
  exec "{sys.executable}" "$@"
fi
exit 0
""",
    )

    env = _clean_wizard_env(tmp_path, fake_bin, env_file)
    env["HOME"] = str(fake_home)
    env["IMEDNET_CONFIG_FILE"] = str(config_file)
    env["IMEDNET_CREDENTIAL_BACKEND"] = "vault"
    env["IMEDNET_VAULT_PATH"] = str(vault_path)
    env["IMEDNET_VAULT_KEY"] = vault_key

    proc, master_fd = _spawn_wizard_in_pty(wizard_path, env=env, cwd=tmp_path)
    try:
        output = _advance_wizard_stages_1_to_3(master_fd)

        output = _read_pty_until(
            master_fd,
            "Select authentication mode [1/2/3, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "Enter IMEDNET_BASE_URL [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"https://edc.uat.imednetapi.com\n")

        output = _read_pty_until(
            master_fd,
            "Enter default IMEDNET_STUDY_KEY (or press Enter to discover dynamically):",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"STUDY-UAT\n")

        output = _read_pty_until(
            master_fd,
            "Save these settings as a named profile with 'imednet profile add'?",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"y\n")

        output = _read_pty_until(
            master_fd,
            "Enter profile name [press Enter for default]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"uat\n")

        output = _read_pty_until(
            master_fd,
            "Select credential storage [1/2, default 1]:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"1\n")

        output = _read_pty_until(
            master_fd,
            "iMednet API Key:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"uat-api-new\n")

        output = _read_pty_until(
            master_fd,
            "iMednet Security Key:",
            timeout=15.0,
            buf=output,
        )
        os.write(master_fd, b"uat-sec-new\n")

        output = _finish_wizard_guardrails_and_stage6(master_fd, output)
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_pty_proc(proc, master_fd)

    # Verify Stage 6 real-CLI auth status and real load_config() succeeded for 'uat'.
    assert "Active credential source: vault (api-key)" in output
    assert "Active profile:           uat" in output
    assert "Persistent backend:       vault (configured)" in output
    assert (
        "Config loaded successfully. Mode: live (https://edc.uat.imednetapi.com) "
        "| Simulation: False | Default study: STUDY-UAT"
    ) in output

    # Verify config.toml recorded active_profile and auth_mode accurately.
    cfg_data = tomllib.loads(config_file.read_text(encoding="utf-8"))
    assert cfg_data["active_profile"] == "uat"
    assert cfg_data["profiles"]["uat"]["auth_mode"] == "api-key"
    assert cfg_data["profiles"]["uat"]["base_url"] == "https://edc.uat.imednetapi.com"
    assert cfg_data["profiles"]["uat"]["study_key"] == "STUDY-UAT"

    # Verify encrypted vault slot isolation: uat saved, prod untouched, default slot empty.
    uat_creds = EncryptedFileCredentialStore(
        path=vault_path, key=vault_key, profile="uat"
    ).get_credentials()
    assert uat_creds is not None
    assert uat_creds.api_key == "uat-api-new"  # pragma: allowlist secret
    assert uat_creds.security_key == "uat-sec-new"  # pragma: allowlist secret

    prod_creds_after = EncryptedFileCredentialStore(
        path=vault_path, key=vault_key, profile="prod"
    ).get_credentials()
    assert prod_creds_after is not None
    assert prod_creds_after.api_key == "prod-api-original"  # pragma: allowlist secret
    assert prod_creds_after.security_key == "prod-sec-original"  # pragma: allowlist secret

    default_creds = EncryptedFileCredentialStore(
        path=vault_path, key=vault_key, profile=None
    ).get_credentials()
    assert default_creds is None

    # Verify .env contains no plaintext secrets or overridden base_url/study_key.
    env_contents = env_file.read_text(encoding="utf-8")
    assert "IMEDNET_API_KEY=" not in env_contents
    assert "IMEDNET_SECURITY_KEY=" not in env_contents
    assert "IMEDNET_BASE_URL=" not in env_contents
    assert "IMEDNET_STUDY_KEY=" not in env_contents
