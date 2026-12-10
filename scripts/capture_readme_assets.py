#!/usr/bin/env python3
"""Capture theme-aware README product screenshots and TUI SVGs.

Generates:
- ``docs/assets/explorer-light.png`` and ``docs/assets/explorer-dark.png`` from the
  Sphinx Simulation Scenario Explorer (``#interactive-showcase-root``).
- ``docs/assets/tui-light.svg`` and ``docs/assets/tui-dark.svg`` from headless
  ``ImednetTuiApp`` running in ``simulation_mode=True``.
- ``docs/assets/social-preview.png`` (1280x640) rasterized from
  ``docs/assets/social-preview.svg``.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import http.server
import importlib.util
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = REPO_ROOT / "docs"
ASSETS_DIR = DOCS_DIR / "assets"
DEFAULT_HTML_DIR = DOCS_DIR / "_build" / "html"


def _ensure_docs_built(html_dir: Path, *, rebuild: bool = False) -> None:
    """Build Sphinx HTML docs when missing or when rebuild is requested."""
    index_html = html_dir / "index.html"
    if index_html.is_file() and not rebuild:
        return
    print(f"Building Sphinx HTML documentation into {html_dir}...")
    cmd = [sys.executable, "-m", "sphinx", "-b", "html", str(DOCS_DIR), str(html_dir)]
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP handler that suppresses per-request stdout noise."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Discard standard request logging."""


def _start_static_server(directory: Path) -> tuple[socketserver.TCPServer, int]:
    """Serve *directory* on an ephemeral localhost port in a daemon thread."""
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _find_chrome_binary() -> str | None:
    """Locate a Chromium or Google Chrome executable on the host."""
    for candidate in (
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def _capture_with_playwright(
    base_url: str,
    *,
    capture_explorer: bool,
    capture_social: bool,
) -> None:
    """Capture explorer and social-preview PNG images using Playwright."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        launch_kwargs: dict[str, object] = {"headless": True}
        chrome_bin = _find_chrome_binary()
        if chrome_bin:
            launch_kwargs["executable_path"] = chrome_bin
        browser = p.chromium.launch(**launch_kwargs)
        try:
            if capture_explorer:
                for scheme in ("light", "dark"):
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 900},
                        color_scheme=scheme,
                        device_scale_factor=1.5,
                    )
                    page = context.new_page()
                    page.goto(f"{base_url}/index.html", wait_until="networkidle")
                    page.evaluate(
                        "(theme) => { document.body.dataset.theme = theme; }",
                        scheme,
                    )
                    page.wait_for_timeout(300)
                    target = page.locator("#interactive-showcase-root")
                    target.scroll_into_view_if_needed()
                    page.wait_for_timeout(200)
                    out_path = ASSETS_DIR / f"explorer-{scheme}.png"
                    target.screenshot(path=str(out_path))
                    print(f"Captured {out_path.relative_to(REPO_ROOT)}")
                    context.close()

            if capture_social:
                social_svg = ASSETS_DIR / "social-preview.svg"
                if social_svg.is_file():
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 640},
                        color_scheme="light",
                        device_scale_factor=1,
                    )
                    page = context.new_page()
                    page.goto(social_svg.as_uri(), wait_until="load")
                    page.wait_for_timeout(150)
                    out_path = ASSETS_DIR / "social-preview.png"
                    page.screenshot(path=str(out_path), full_page=False)
                    print(f"Captured {out_path.relative_to(REPO_ROOT)}")
                    context.close()
        finally:
            browser.close()


def _capture_with_chrome_cli(
    base_url: str,
    *,
    capture_explorer: bool,
    capture_social: bool,
) -> None:
    """Fallback capture using headless Chrome when Playwright is not installed."""
    chrome_bin = _find_chrome_binary()
    if not chrome_bin:
        raise RuntimeError(
            "Neither Playwright nor a local Chrome/Chromium binary is available for web capture."
        )

    if capture_social:
        social_svg = ASSETS_DIR / "social-preview.svg"
        if social_svg.is_file():
            out_path = ASSETS_DIR / "social-preview.png"
            subprocess.run(
                [
                    chrome_bin,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--hide-scrollbars",
                    "--window-size=1280,640",
                    f"--screenshot={out_path}",
                    social_svg.as_uri(),
                ],
                check=True,
                capture_output=True,
            )
            print(f"Captured {out_path.relative_to(REPO_ROOT)} (Chrome CLI)")

    if capture_explorer:
        for scheme in ("light", "dark"):
            out_path = ASSETS_DIR / f"explorer-{scheme}.png"
            extra_flags = ["--force-dark-mode"] if scheme == "dark" else []
            subprocess.run(
                [
                    chrome_bin,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--hide-scrollbars",
                    "--window-size=1280,820",
                    *extra_flags,
                    f"--screenshot={out_path}",
                    f"{base_url}/index.html#interactive-showcase",
                ],
                check=True,
                capture_output=True,
            )
            print(f"Captured {out_path.relative_to(REPO_ROOT)} (Chrome CLI)")


async def _capture_tui_svgs_async() -> None:
    """Export light and dark Textual TUI SVGs using simulation_mode=True."""
    from imednet import ImednetSDK
    from imednet_tui.app import ImednetTuiApp

    theme_outputs = (
        ("textual-light", ASSETS_DIR / "tui-light.svg"),
        ("textual-dark", ASSETS_DIR / "tui-dark.svg"),
    )
    for theme_name, out_path in theme_outputs:
        sdk = ImednetSDK(simulation_mode=True)
        app = ImednetTuiApp(sdk=sdk)
        async with app.run_test(size=(120, 36)) as pilot:
            app.theme = theme_name
            await pilot.pause(0.4)
            await pilot.press("enter")
            await pilot.pause(0.6)
            svg = app.export_screenshot(title="imednet tui --simulation")
        # Normalize typographic dashes and strip trailing whitespace for pre-commit.
        svg = svg.replace("\u2014", "-").replace("\u2013", "-")
        svg = "\n".join(line.rstrip() for line in svg.splitlines()) + "\n"
        out_path.write_text(svg, encoding="utf-8")
        print(f"Captured {out_path.relative_to(REPO_ROOT)} ({len(svg)} bytes)")


def capture_tui_svgs() -> None:
    """Run headless Textual capture for light and dark TUI SVGs."""
    asyncio.run(_capture_tui_svgs_async())


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description="Capture README visual assets.")
    parser.add_argument(
        "--html-dir",
        type=Path,
        default=DEFAULT_HTML_DIR,
        help="Path to built Sphinx HTML directory (default: docs/_build/html).",
    )
    parser.add_argument(
        "--rebuild-docs",
        action="store_true",
        help="Force rebuilding Sphinx HTML docs before capturing.",
    )
    parser.add_argument("--skip-web", action="store_true", help="Skip Sphinx explorer capture.")
    parser.add_argument("--skip-tui", action="store_true", help="Skip Textual TUI SVG capture.")
    parser.add_argument(
        "--skip-social",
        action="store_true",
        help="Skip rasterizing docs/assets/social-preview.png.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """Run the configured asset capture steps."""
    args = parse_args(argv)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    if not args.skip_tui:
        capture_tui_svgs()

    if not args.skip_web or not args.skip_social:
        if not args.skip_web:
            _ensure_docs_built(args.html_dir, rebuild=args.rebuild_docs)
        server, port = _start_static_server(args.html_dir if args.html_dir.is_dir() else ASSETS_DIR)
        try:
            base_url = f"http://127.0.0.1:{port}"
            time.sleep(0.1)
            if importlib.util.find_spec("playwright") is not None:
                _capture_with_playwright(
                    base_url,
                    capture_explorer=not args.skip_web,
                    capture_social=not args.skip_social,
                )
            else:
                _capture_with_chrome_cli(
                    base_url,
                    capture_explorer=not args.skip_web,
                    capture_social=not args.skip_social,
                )
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
