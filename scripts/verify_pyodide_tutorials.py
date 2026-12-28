#!/usr/bin/env python3
"""Headless Chromium Playwright verification gate for interactive Pyodide tutorials."""

from __future__ import annotations

import argparse
import contextlib
import functools
import http.client
import json
import os
import re
import shutil
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

EXPECTED_WHEEL_PREFIXES: tuple[str, ...] = (
    "imednet-",
    "imednet_workflows-",
    "imednet_plugins_sinks-",
)
FORBIDDEN_WHEEL_SUBSTRINGS: tuple[str, ...] = (
    "apache_airflow_providers_imednet",
    "imednet_tui",
    "imednet_workspace",
)
EXPECTED_PYODIDE_PACKAGES: tuple[str, ...] = (
    "micropip",
    "pydantic",
    "cryptography",
    "pandas",
    "ssl",
    "sqlite3",
)
EXPECTED_REQUIREMENTS: tuple[str, ...] = (
    "httpx",
    "tenacity",
    "defusedxml",
    "python-dotenv",
    "filelock",
)
TUTORIAL_PAGES: tuple[str, ...] = (
    "tutorials/python_quick_start.html",
    "tutorials/async_quick_start.html",
)

CONFIG_SCRIPT_PATTERN = re.compile(
    r'<script\s+id="imednet-pyodide-config"\s+type="application/json">\s*(.*?)\s*</script>',
    re.DOTALL,
)
CONTENT_ROOT_PATTERN = re.compile(r'<html[^>]*\bdata-content_root="([^"]*)"', re.IGNORECASE)
LEGACY_BINDER_LABEL_PATTERN = re.compile(r"\bmybinder(?:\.org)?\b", re.IGNORECASE)


class _QuietStaticHandler(SimpleHTTPRequestHandler):
    """Static file HTTP handler suppressing per-request stderr noise."""

    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".whl": "application/zip",
        ".wasm": "application/wasm",
    }

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _QuietHTTPServer(ThreadingHTTPServer):
    """Multi-threaded local static server with expanded listen backlog."""

    request_queue_size = 128
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)  # type: ignore[arg-type]


def _ensure_open_file_headroom(target_soft: int = 65536) -> None:
    """Raise soft RLIMIT_NOFILE toward the hard limit so Chromium + HTTP threads avoid EMFILE."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        desired = target_soft if hard == resource.RLIM_INFINITY else min(hard, target_soft)
        if soft < desired:
            resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
    except Exception:
        return


@contextlib.contextmanager
def _single_cpu_affinity_guard() -> Iterator[None]:
    """Pin Chromium subprocesses to one vCPU to prevent inter-core CLOCK_MONOTONIC skew SIGTRAPs."""
    get_affinity = getattr(os, "sched_getaffinity", None)
    set_affinity = getattr(os, "sched_setaffinity", None)
    original_cpus: set[int] | None = None
    if callable(get_affinity) and callable(set_affinity):
        try:
            current = set(get_affinity(0))
            if len(current) > 1:
                original_cpus = current
                set_affinity(0, {min(current)})
        except OSError:
            original_cpus = None
    try:
        yield
    finally:
        if original_cpus is not None and callable(set_affinity):
            with contextlib.suppress(OSError):
                set_affinity(0, original_cpus)


def verify_built_tutorial_html(html_dir: Path) -> list[str]:
    """Verify static HTML invariants for built interactive tutorial pages."""
    errors: list[str] = []
    if not html_dir.is_dir():
        return [f"Built HTML directory not found: {html_dir}"]

    for rel_page in TUTORIAL_PAGES:
        page_path = html_dir / rel_page
        if not page_path.is_file():
            errors.append(f"Expected built tutorial page not found: {page_path}")
            continue

        html_text = page_path.read_text(encoding="utf-8")

        for forbidden in (
            "sphinx-thebe.js",
            "text/x-thebe-config",
            "unpkg.com/thebe",
            "window.thebe_config",
            "mybinder.org",
        ):
            if forbidden in html_text:
                errors.append(
                    f"{rel_page}: Found forbidden legacy Thebe/Binder token '{forbidden}'"
                )

        root_match = CONTENT_ROOT_PATTERN.search(html_text)
        if root_match is None or not root_match.group(1):
            errors.append(f"{rel_page}: Missing non-empty <html data-content_root='...'> attribute")
        elif root_match.group(1) != "../":
            errors.append(
                f"{rel_page}: Expected data-content_root='../' on nested tutorial page, "
                f"got '{root_match.group(1)}'"
            )

        if "thebe-launch-button" not in html_text:
            errors.append(f"{rel_page}: Missing interactive launch button (.thebe-launch-button)")

        cfg_match = CONFIG_SCRIPT_PATTERN.search(html_text)
        if cfg_match is None:
            errors.append(
                f"{rel_page}: Missing <script id='imednet-pyodide-config' type='application/json'>"
            )
            continue

        try:
            config = json.loads(cfg_match.group(1))
        except json.JSONDecodeError as exc:
            errors.append(f"{rel_page}: Invalid JSON in #imednet-pyodide-config: {exc}")
            continue

        wheels = config.get("wheels", [])
        if not isinstance(wheels, list):
            errors.append(f"{rel_page}: 'wheels' in #imednet-pyodide-config must be a list")
            continue

        for prefix in EXPECTED_WHEEL_PREFIXES:
            matched = [w for w in wheels if Path(str(w)).name.startswith(prefix)]
            if not matched:
                errors.append(
                    f"{rel_page}: Missing expected wheel prefix '{prefix}' in #imednet-pyodide-config"
                )
                continue
            wheel_disk_path = html_dir / str(matched[0])
            if not wheel_disk_path.is_file():
                errors.append(
                    f"{rel_page}: Staged wheel missing from built HTML output: {wheel_disk_path}"
                )

        for wheel_entry in wheels:
            for forbidden_whl in FORBIDDEN_WHEEL_SUBSTRINGS:
                if forbidden_whl in str(wheel_entry):
                    errors.append(
                        f"{rel_page}: Non-browser wheel '{wheel_entry}' must be excluded from config"
                    )

        pyodide_pkgs = set(config.get("pyodide_packages", []))
        for pkg in EXPECTED_PYODIDE_PACKAGES:
            if pkg not in pyodide_pkgs:
                errors.append(f"{rel_page}: Missing Pyodide package '{pkg}' in pyodide_packages")

        requirements = config.get("requirements", [])
        for req in EXPECTED_REQUIREMENTS:
            if not any(str(item).startswith(req) for item in requirements):
                errors.append(
                    f"{rel_page}: Missing pure-Python requirement '{req}' in requirements"
                )

        env_cfg = config.get("env", {})
        if not isinstance(env_cfg, dict) or env_cfg.get("IMEDNET_SIMULATION_MODE") != "true":
            errors.append(f"{rel_page}: env.IMEDNET_SIMULATION_MODE must be 'true'")

    return errors


CACHEABLE_UPSTREAM_PREFIXES: tuple[str, ...] = (
    "https://cdn.jsdelivr.net/",
    "https://pypi.org/",
    "https://files.pythonhosted.org/",
)


class PyodideInitializationError(RuntimeError):
    """Raised when the browser Pyodide runtime reports .thebe-status-failed."""


def _is_recoverable_browser_error(exc: BaseException) -> bool:
    """Return True when *exc* represents a transient renderer crash, timeout, or CDN init error."""
    if isinstance(
        exc,
        (
            PyodideInitializationError,
            TimeoutError,
            http.client.HTTPException,
            urllib.error.URLError,
            ssl.SSLError,
        ),
    ):
        return True
    msg = f"{type(exc).__name__}: {exc}"
    return any(
        token in msg
        for token in (
            "Page crashed",
            "Target closed",
            "TargetClosedError",
            "TimeoutError",
            "Execution context was destroyed",
            "IncompleteRead",
            "RemoteDisconnected",
            "net::ERR_",
        )
    )


def _fetch_upstream_with_retry(
    url: str,
    cache: dict[str, tuple[int, str, bytes]],
    cache_lock: threading.Lock,
    max_attempts: int = 4,
) -> tuple[int, str, bytes] | None:
    """Fetch and memoize immutable Pyodide CDN / PyPI artifacts with bounded retry backoff."""
    with cache_lock:
        cached = cache.get(url)
    if cached is not None:
        return cached

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Upstream URL must be an http(s) URL, got: {url!r}")

    for attempt in range(max_attempts):
        req = urllib.request.Request(  # noqa: S310  # Scheme validated as http(s) above
            url,
            headers={
                "User-Agent": "imednet-toolkit-pyodide-verify/1.2",
                "Accept": "*/*",
            },
        )
        try:
            # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # Scheme validated as http(s) above
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # Scheme validated as http(s) above
                status = int(getattr(resp, "status", 200))
                content_type = resp.headers.get("Content-Type") or "application/octet-stream"
                body = resp.read()
            if status == 200:
                entry = (status, content_type, body)
                with cache_lock:
                    cache[url] = entry
                return entry
            if status not in (408, 429, 500, 502, 503, 504):
                return (status, content_type, body)
        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt + 1 >= max_attempts:
                return None
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            ssl.SSLError,
            TimeoutError,
            OSError,
        ):
            if attempt + 1 >= max_attempts:
                return None
        time.sleep(0.5 * (2**attempt))
    return None


def _install_upstream_cache_route(
    context: Any,
    cache: dict[str, tuple[int, str, bytes]],
    cache_lock: threading.Lock,
) -> None:
    """Attach a Playwright route handler caching CDN and PyPI GET assets across browser restarts."""

    def _handle_route(route: Any) -> None:
        req = route.request
        url = req.url
        if req.method == "GET" and url.startswith(CACHEABLE_UPSTREAM_PREFIXES):
            fetched = _fetch_upstream_with_retry(url, cache, cache_lock)
            if fetched is not None:
                status, content_type, body = fetched
                with contextlib.suppress(Exception):
                    route.fulfill(
                        status=status,
                        headers={
                            "Content-Type": content_type,
                            "Access-Control-Allow-Origin": "*",
                        },
                        body=body,
                    )
                return
        with contextlib.suppress(Exception):
            route.continue_()

    context.route("**/*", _handle_route)


def _launch_browser(playwright_instance: Any) -> Any:
    """Launch headless Chromium using Playwright's browser cache or pre-installed system Chrome."""
    _ensure_open_file_headroom()
    launch_args = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-features=BackForwardCache",
    ]
    try:
        return playwright_instance.chromium.launch(headless=True, args=launch_args)
    except Exception:
        ms_pw_dir = Path.home() / ".cache" / "ms-playwright"
        candidates = (
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            *[
                str(p)
                for p in sorted(
                    ms_pw_dir.glob("chromium-*/chrome-linux*/chrome"),
                    reverse=True,
                )
            ],
            *[
                str(p)
                for p in sorted(
                    ms_pw_dir.glob(
                        "chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell"
                    ),
                    reverse=True,
                )
            ],
        )
        for candidate in candidates:
            if shutil.which(candidate) or Path(candidate).is_file():
                return playwright_instance.chromium.launch(
                    headless=True,
                    executable_path=candidate,
                    args=launch_args,
                )
        raise


def _wait_for_pyodide_ready(page: Any, timeout_ms: int, page_name: str) -> None:
    """Wait for Pyodide launch button to reach ready state, failing fast on failed state."""
    state_handle = page.wait_for_function(
        """() => {
            const btn = document.querySelector(".thebe-launch-button");
            if (!btn) return false;
            if (btn.classList.contains("thebe-status-ready")) return "ready";
            if (btn.classList.contains("thebe-status-failed")) {
                return "failed:" + (btn.getAttribute("title") || btn.textContent || "");
            }
            return false;
        }""",
        timeout=timeout_ms,
    )
    state_val = str(state_handle.json_value())
    if state_val.startswith("failed:"):
        raise PyodideInitializationError(
            f"{page_name}: Pyodide runtime failed to initialize ({state_val[len('failed:') :].strip()})"
        )


def _run_cell_and_wait(page: Any, cell_index: int, timeout_ms: int) -> dict[str, str]:
    """Click Run on a transformed cell and wait until execution status settles."""
    cell_selector = f"#thebe-codecell-{cell_index}"
    run_selector = f"{cell_selector} .thebelab-run-button"
    status_selector = f"{cell_selector} .thebelab-cell-status"

    page.locator(status_selector).evaluate("el => { el.textContent = ''; }")
    page.locator(run_selector).click()
    page.wait_for_function(
        """([sel]) => {
            const el = document.querySelector(sel);
            if (!el) return false;
            const txt = (el.textContent || "").trim();
            return txt.startsWith("Execution completed");
        }""",
        arg=[status_selector],
        timeout=timeout_ms,
    )

    status_text = (page.locator(status_selector).text_content() or "").strip()
    log_loc = page.locator(f"{cell_selector} .thebe-log")
    stdout_loc = page.locator(f"{cell_selector} .thebe-stdout")
    stderr_loc = page.locator(f"{cell_selector} .thebe-stderr")
    log_text = log_loc.text_content() if log_loc.count() > 0 else ""
    stdout_text = stdout_loc.text_content() if stdout_loc.count() > 0 else ""
    stderr_text = stderr_loc.text_content() if stderr_loc.count() > 0 else ""
    return {
        "status": status_text,
        "log": log_text or "",
        "stdout": stdout_text or "",
        "stderr": stderr_text or "",
    }


def _run_tutorial_page_with_retry(
    playwright_instance: Any,
    *,
    url: str,
    timeout_ms: int,
    upstream_cache: dict[str, tuple[int, str, bytes]],
    upstream_cache_lock: threading.Lock,
    verify_fn: Callable[[Any, dict[str, int], list[str]], None],
    port: int,
    init_script: str | None = None,
    max_attempts: int = 3,
) -> list[str]:
    """Execute a tutorial page session in an isolated Chromium browser with full-session retries."""
    for attempt in range(max_attempts):
        browser = _launch_browser(playwright_instance)
        context: Any = None
        page: Any = None
        wheel_responses: dict[str, int] = {}
        attempt_errors: list[str] = []

        def _record_wheel_response(
            response: Any,
            _store: dict[str, int] = wheel_responses,
        ) -> None:
            if response.url.endswith(".whl") and f"127.0.0.1:{port}" in response.url:
                _store[Path(response.url).name] = response.status

        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1100})
            _install_upstream_cache_route(context, upstream_cache, upstream_cache_lock)
            page = context.new_page()
            if init_script is not None:
                page.add_init_script(init_script)
            page.on("response", _record_wheel_response)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            verify_fn(page, wheel_responses, attempt_errors)
            return attempt_errors
        except Exception as exc:
            if not _is_recoverable_browser_error(exc) or attempt + 1 >= max_attempts:
                raise
            print(
                f"Retrying {url} in fresh Chromium after transient failure "
                f"(attempt {attempt + 1}/{max_attempts}): {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            time.sleep(1.0 * (attempt + 1))
        finally:
            if page is not None:
                with contextlib.suppress(Exception):
                    page.close()
            if context is not None:
                with contextlib.suppress(Exception):
                    context.close()
            with contextlib.suppress(Exception):
                browser.close()
    raise RuntimeError(f"Exhausted retries verifying {url}")


def verify_tutorials_in_browser(
    html_dir: Path,
    timeout_ms: int = 120_000,
    screenshot_dir: Path | None = None,
) -> list[str]:
    """Serve built HTML locally and execute all interactive tutorial cells in headless Chromium."""
    import mimetypes

    from playwright.sync_api import sync_playwright

    _ensure_open_file_headroom()
    mimetypes.init()
    errors: list[str] = []
    upstream_cache: dict[str, tuple[int, str, bytes]] = {}
    upstream_cache_lock = threading.Lock()
    handler = functools.partial(_QuietStaticHandler, directory=str(html_dir.resolve()))
    server = _QuietHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    if screenshot_dir is not None:
        screenshot_dir.mkdir(parents=True, exist_ok=True)

    try:
        with _single_cpu_affinity_guard(), sync_playwright() as playwright_instance:
            # 1. Verify synchronous + mixed tutorial cells on tutorials/python_quick_start.html
            def _verify_quick_start(
                qs_page: Any,
                qs_wheel_responses: dict[str, int],
                page_errors: list[str],
            ) -> None:
                qs_page.evaluate(
                    """() => {
                        window.__pyodideUnhandledRejections = [];
                        window.addEventListener("unhandledrejection", (ev) => {
                            ev.preventDefault();
                            window.__pyodideUnhandledRejections.push(
                                String(ev.reason && (ev.reason.message || ev.reason))
                            );
                        });
                    }"""
                )
                pre_launch_scroll_height = int(
                    qs_page.evaluate("() => document.documentElement.scrollHeight")
                )

                launch_btn = qs_page.locator(".thebe-launch-button").first
                initial_label = (launch_btn.text_content() or "").strip()
                if LEGACY_BINDER_LABEL_PATTERN.search(initial_label):
                    page_errors.append(
                        f"python_quick_start.html: Launch button showed Binder label: '{initial_label}'"
                    )

                launch_btn.click()
                _wait_for_pyodide_ready(qs_page, timeout_ms, "python_quick_start.html")
                ready_label = (launch_btn.text_content() or "").strip()
                if LEGACY_BINDER_LABEL_PATTERN.search(ready_label):
                    page_errors.append(
                        f"python_quick_start.html: Ready button showed Binder label: '{ready_label}'"
                    )
                if ready_label not in ("Pyodide (WebAssembly): ready", "Pyodide Ready"):
                    page_errors.append(
                        f"python_quick_start.html: Unexpected ready button text '{ready_label}'"
                    )

                post_launch_scroll_height = int(
                    qs_page.evaluate("() => document.documentElement.scrollHeight")
                )
                height_drop = pre_launch_scroll_height - post_launch_scroll_height
                if height_drop > 150:
                    page_errors.append(
                        f"python_quick_start.html: Page scrollHeight dropped by {height_drop}px "
                        f"({pre_launch_scroll_height} -> {post_launch_scroll_height})"
                    )

                geometry_audit = qs_page.evaluate(
                    """() => {
                        return Array.from(document.querySelectorAll(".thebelab-cell")).map((cell, idx) => {
                            const cs = getComputedStyle(cell);
                            const innerWidth =
                                cell.clientWidth -
                                (parseFloat(cs.paddingLeft) || 0) -
                                (parseFloat(cs.paddingRight) || 0);
                            const hl = cell.querySelector(":scope > .highlight");
                            const editor = cell.querySelector(".thebe-editor");
                            const controls = cell.querySelector(".thebelab-controls");
                            const edRect = editor.getBoundingClientRect();
                            const ctrlRect = controls.getBoundingClientRect();
                            return {
                                idx,
                                display: cs.display,
                                highlightHidden: !hl || hl.getClientRects().length === 0,
                                innerWidth,
                                editorWidth: edRect.width,
                                editorHeight: edRect.height,
                                controlsBelowEditor: ctrlRect.top >= edRect.bottom - 1,
                                hasReset: Boolean(controls.querySelector(".thebelab-reset-button")),
                                hasCopy: Boolean(controls.querySelector(".thebelab-copy-button")),
                                flexWrap: getComputedStyle(controls).flexWrap
                            };
                        });
                    }"""
                )
                for g_item in geometry_audit:
                    if g_item["display"] != "block":
                        page_errors.append(
                            f"python_quick_start.html cell {g_item['idx']}: Expected display:block, got {g_item['display']!r}"
                        )
                    if not g_item["highlightHidden"]:
                        page_errors.append(
                            f"python_quick_start.html cell {g_item['idx']}: Static .highlight remained visible"
                        )
                    if (
                        g_item["editorWidth"] < g_item["innerWidth"] - 4
                        or g_item["editorWidth"] < 400
                    ):
                        page_errors.append(
                            f"python_quick_start.html cell {g_item['idx']}: Editor collapsed to "
                            f"{g_item['editorWidth']:.1f}px (innerWidth={g_item['innerWidth']:.1f}px)"
                        )
                    if not g_item["controlsBelowEditor"]:
                        page_errors.append(
                            f"python_quick_start.html cell {g_item['idx']}: Controls did not stack below editor"
                        )
                    if not g_item["hasReset"] or not g_item["hasCopy"]:
                        page_errors.append(
                            f"python_quick_start.html cell {g_item['idx']}: Missing Reset or Copy toolbar button"
                        )
                    if g_item["flexWrap"] != "wrap":
                        page_errors.append(
                            f"python_quick_start.html cell {g_item['idx']}: Expected flex-wrap:wrap on .thebelab-controls, got {g_item['flexWrap']!r}"
                        )

                cell0_pre_output_width = (
                    float(geometry_audit[0]["editorWidth"]) if geometry_audit else 0.0
                )

                for prefix in EXPECTED_WHEEL_PREFIXES:
                    matched_statuses = [
                        status
                        for name, status in qs_wheel_responses.items()
                        if name.startswith(prefix)
                    ]
                    if not matched_statuses or matched_statuses[-1] != 200:
                        page_errors.append(
                            f"python_quick_start.html: Expected HTTP 200 for wheel '{prefix}*', "
                            f"observed {qs_wheel_responses}"
                        )

                cell_count = qs_page.locator(".thebelab-cell").count()
                if cell_count != 3:
                    page_errors.append(
                        f"python_quick_start.html: Expected 3 interactive Python cells, found {cell_count}"
                    )

                for idx in range(cell_count):
                    outcome = _run_cell_and_wait(qs_page, idx, timeout_ms)
                    if outcome["status"] != "Execution completed.":
                        page_errors.append(
                            f"python_quick_start.html cell {idx}: Expected 'Execution completed.', "
                            f"got '{outcome['status']}' (stderr: {outcome['stderr']!r})"
                        )
                    if "Traceback (most recent call last)" in outcome["stderr"]:
                        page_errors.append(
                            f"python_quick_start.html cell {idx}: Unexpected traceback in stderr:\n"
                            f"{outcome['stderr']}"
                        )
                    if idx == 0:
                        if "http_request" not in outcome["log"]:
                            page_errors.append(
                                f"python_quick_start.html cell 0: Expected http_request JSON telemetry in pre.thebe-log, got {outcome['log']!r}"
                            )
                        if outcome["stderr"].strip():
                            page_errors.append(
                                f"python_quick_start.html cell 0: Non-error telemetry leaked into danger pre.thebe-stderr: {outcome['stderr']!r}"
                            )

                cell0_post_output = qs_page.evaluate(
                    """() => {
                        const cell = document.getElementById("thebe-codecell-0");
                        const edRect = cell.querySelector(".thebe-editor").getBoundingClientRect();
                        const ctrlRect = cell.querySelector(".thebelab-controls").getBoundingClientRect();
                        const outRect = cell.querySelector(".thebelab-output").getBoundingClientRect();
                        const logEl = cell.querySelector(".thebe-log");
                        const outEl = cell.querySelector(".thebe-stdout");
                        return {
                            editorWidth: edRect.width,
                            outputBelowControls: outRect.top >= ctrlRect.bottom - 2,
                            logAboveStdout: Boolean(
                                logEl &&
                                outEl &&
                                logEl.getBoundingClientRect().bottom <= outEl.getBoundingClientRect().top + 2
                            ),
                            logColor: logEl ? getComputedStyle(logEl).color : ""
                        };
                    }"""
                )
                if abs(cell0_post_output["editorWidth"] - cell0_pre_output_width) > 2:
                    page_errors.append(
                        "python_quick_start.html cell 0: Editor width changed after output rendered "
                        f"({cell0_pre_output_width:.1f}px -> {cell0_post_output['editorWidth']:.1f}px)"
                    )
                if not cell0_post_output["outputBelowControls"]:
                    page_errors.append(
                        "python_quick_start.html cell 0: Output container did not stack below controls"
                    )
                if not cell0_post_output["logAboveStdout"]:
                    page_errors.append(
                        "python_quick_start.html cell 0: Expected neutral pre.thebe-log above pre.thebe-stdout"
                    )

                if screenshot_dir is not None:
                    qs_page.screenshot(
                        path=str(screenshot_dir / "quick_start_pyodide.png"),
                        full_page=True,
                    )

                # Verify SimulationTransport routing, plugin wheel imports, mixed INFO+error logs,
                # SystemExit capture, Copy (including denial fallback), Reset, and 320px wrapping
                if cell_count >= 3:
                    editor = qs_page.locator("#thebe-codecell-2 .thebe-editor")
                    original_cell2_code = editor.input_value()

                    editor.fill(
                        "import imednet_workflows, imednet_sinks\n"
                        "assert type(sdk._client._transport).__name__ == 'SimulationTransport', "
                        "type(sdk._client._transport).__name__\n"
                        "print('PLUGINS_READY', sdk.workflows is not None, sdk.sinks is not None)\n"
                    )
                    plugin_outcome = _run_cell_and_wait(qs_page, 2, timeout_ms)
                    if (
                        plugin_outcome["status"] != "Execution completed."
                        or "PLUGINS_READY True True" not in plugin_outcome["stdout"]
                    ):
                        page_errors.append(
                            f"python_quick_start.html plugin check failed: {plugin_outcome}"
                        )

                    editor.fill(
                        "import logging\n"
                        "from imednet.utils import configure_json_logging\n"
                        "configure_json_logging()\n"
                        "logging.info('mixed_telemetry_event')\n"
                        "raise ValueError('mixed_failure_boom')\n"
                    )
                    mixed_outcome = _run_cell_and_wait(qs_page, 2, timeout_ms)
                    if mixed_outcome["status"] != "Execution completed with errors.":
                        page_errors.append(
                            f"python_quick_start.html mixed INFO+traceback status mismatch: {mixed_outcome}"
                        )
                    if "mixed_telemetry_event" not in mixed_outcome["log"]:
                        page_errors.append(
                            f"python_quick_start.html mixed INFO+traceback lost neutral log: {mixed_outcome}"
                        )
                    if (
                        "mixed_telemetry_event" in mixed_outcome["stderr"]
                        or "ValueError: mixed_failure_boom" not in mixed_outcome["stderr"]
                    ):
                        page_errors.append(
                            f"python_quick_start.html mixed INFO+traceback misclassified stderr: {mixed_outcome}"
                        )

                    colors_cmp = qs_page.evaluate(
                        """() => {
                            const logEl = document.querySelector("#thebe-codecell-2 .thebe-log");
                            const errEl = document.querySelector("#thebe-codecell-2 .thebe-stderr");
                            return {
                                logColor: logEl ? getComputedStyle(logEl).color : "",
                                errColor: errEl ? getComputedStyle(errEl).color : ""
                            };
                        }"""
                    )
                    if (
                        not colors_cmp["logColor"]
                        or colors_cmp["logColor"] == colors_cmp["errColor"]
                    ):
                        page_errors.append(
                            f"python_quick_start.html: Neutral pre.thebe-log color matched danger pre.thebe-stderr ({colors_cmp})"
                        )

                    editor.fill(
                        "import sys\n"
                        "print('BUFFERED_STDOUT')\n"
                        "print('Error: missing credentials', file=sys.stderr)\n"
                        "sys.exit(1)\n"
                    )
                    exit_outcome = _run_cell_and_wait(qs_page, 2, timeout_ms)
                    if exit_outcome["status"] != "Execution completed with errors.":
                        page_errors.append(
                            f"python_quick_start.html SystemExit(1) status mismatch: {exit_outcome}"
                        )
                    if "BUFFERED_STDOUT" not in exit_outcome["stdout"]:
                        page_errors.append(
                            f"python_quick_start.html SystemExit(1) lost buffered stdout: {exit_outcome}"
                        )
                    if (
                        "Error: missing credentials" not in exit_outcome["stderr"]
                        or "SystemExit: 1" not in exit_outcome["stderr"]
                    ):
                        page_errors.append(
                            f"python_quick_start.html SystemExit(1) lost stderr/exit status: {exit_outcome}"
                        )

                    # Verify Copy success and clipboard write denial fallback without unhandled rejections
                    qs_page.evaluate(
                        """() => {
                            window.__copiedPayloads = [];
                            Object.defineProperty(navigator, "clipboard", {
                                configurable: true,
                                value: {
                                    writeText: async (txt) => {
                                        window.__copiedPayloads.push(txt);
                                    }
                                }
                            });
                        }"""
                    )
                    qs_page.locator("#thebe-codecell-2 .thebelab-copy-button").click()
                    qs_page.wait_for_function(
                        """() => (document.querySelector("#thebe-codecell-2 .thebelab-cell-status").textContent || "").includes("Copied code")""",
                        timeout=5_000,
                    )
                    copied_payloads = qs_page.evaluate("() => window.__copiedPayloads")
                    if not copied_payloads or "sys.exit(1)" not in copied_payloads[-1]:
                        page_errors.append(
                            f"python_quick_start.html Copy button did not copy active editor code: {copied_payloads}"
                        )

                    qs_page.evaluate(
                        """() => {
                            Object.defineProperty(navigator, "clipboard", {
                                configurable: true,
                                value: {
                                    writeText: () => Promise.reject(new DOMException("Denied", "NotAllowedError"))
                                }
                            });
                        }"""
                    )
                    qs_page.locator("#thebe-codecell-2 .thebelab-copy-button").click()
                    qs_page.wait_for_function(
                        """() => (document.querySelector("#thebe-codecell-2 .thebelab-cell-status").textContent || "").includes("Clipboard access denied")""",
                        timeout=5_000,
                    )

                    # Verify Reset restores original code and clears output
                    qs_page.locator("#thebe-codecell-2 .thebelab-reset-button").click()
                    reset_state = qs_page.evaluate(
                        """() => ({
                            value: document.querySelector("#thebe-codecell-2 .thebe-editor").value,
                            outputHtml: document.querySelector("#thebe-codecell-2 .thebe-output-area").innerHTML,
                            status: (document.querySelector("#thebe-codecell-2 .thebelab-cell-status").textContent || "").trim(),
                            unhandled: window.__pyodideUnhandledRejections || []
                        })"""
                    )
                    if reset_state["value"] != original_cell2_code:
                        page_errors.append(
                            "python_quick_start.html Reset button did not restore original code"
                        )
                    if reset_state["outputHtml"] != "":
                        page_errors.append(
                            f"python_quick_start.html Reset button did not clear output: {reset_state['outputHtml']!r}"
                        )
                    if reset_state["status"] != "Cell reset to original code.":
                        page_errors.append(
                            f"python_quick_start.html Reset button unexpected status: {reset_state['status']!r}"
                        )
                    if reset_state["unhandled"]:
                        page_errors.append(
                            f"python_quick_start.html observed unhandled promise rejections: {reset_state['unhandled']}"
                        )

                    # Verify 320px narrow viewport wraps toolbar controls cleanly without horizontal squeeze
                    qs_page.set_viewport_size({"width": 320, "height": 800})
                    narrow_audit = qs_page.evaluate(
                        """() => {
                            const cell = document.getElementById("thebe-codecell-0");
                            const cs = getComputedStyle(cell);
                            const innerWidth =
                                cell.clientWidth -
                                (parseFloat(cs.paddingLeft) || 0) -
                                (parseFloat(cs.paddingRight) || 0);
                            const edRect = cell.querySelector(".thebe-editor").getBoundingClientRect();
                            const controls = cell.querySelector(".thebelab-controls");
                            return {
                                innerWidth,
                                editorWidth: edRect.width,
                                controlsOverflow: controls.scrollWidth > controls.clientWidth + 1,
                                flexWrap: getComputedStyle(controls).flexWrap
                            };
                        }"""
                    )
                    if (
                        narrow_audit["editorWidth"] < narrow_audit["innerWidth"] - 4
                        or narrow_audit["editorWidth"] < 200
                    ):
                        page_errors.append(
                            f"python_quick_start.html 320px viewport squeezed editor: {narrow_audit}"
                        )
                    if narrow_audit["controlsOverflow"] or narrow_audit["flexWrap"] != "wrap":
                        page_errors.append(
                            f"python_quick_start.html 320px viewport overflowed .thebelab-controls: {narrow_audit}"
                        )
                    qs_page.set_viewport_size({"width": 1440, "height": 1100})

            errors.extend(
                _run_tutorial_page_with_retry(
                    playwright_instance,
                    url=f"http://127.0.0.1:{port}/tutorials/python_quick_start.html",
                    timeout_ms=timeout_ms,
                    upstream_cache=upstream_cache,
                    upstream_cache_lock=upstream_cache_lock,
                    verify_fn=_verify_quick_start,
                    port=port,
                )
            )

            # 2. Verify async tutorial cell on tutorials/async_quick_start.html
            #    in a fresh Chromium process while sharing cached CDN/PyPI bytes
            strip_url_root_script = """
                (() => {
                    let _docOpts = {};
                    Object.defineProperty(window, "DOCUMENTATION_OPTIONS", {
                        configurable: true,
                        enumerable: true,
                        get() { return _docOpts; },
                        set(val) {
                            const copy = Object.assign({}, val || {});
                            delete copy.URL_ROOT;
                            _docOpts = copy;
                        }
                    });
                })();
                """

            def _verify_async_quick_start(
                async_page: Any,
                async_wheel_responses: dict[str, int],
                page_errors: list[str],
            ) -> None:
                url_root_absent = async_page.evaluate(
                    "() => typeof DOCUMENTATION_OPTIONS === 'undefined' || !('URL_ROOT' in DOCUMENTATION_OPTIONS)"
                )
                if not url_root_absent:
                    page_errors.append(
                        "async_quick_start.html: Failed to strip DOCUMENTATION_OPTIONS.URL_ROOT"
                    )

                async_launch = async_page.locator(".thebe-launch-button").first

                # Simulate transient startup failure on first launch and verify retry recovery
                injected_wheel_failure = False

                def _fail_first_wheel_once(route: Any) -> None:
                    nonlocal injected_wheel_failure
                    if (
                        not injected_wheel_failure
                        and "/_static/wheels/imednet-" in route.request.url
                    ):
                        injected_wheel_failure = True
                        route.fulfill(
                            status=503,
                            headers={"Content-Type": "text/plain"},
                            body="Simulated wheel outage",
                        )
                        return
                    route.continue_()

                async_page.route("**/*.whl", _fail_first_wheel_once)
                async_launch.click()
                async_page.wait_for_function(
                    """() => {
                        const btn = document.querySelector(".thebe-launch-button");
                        return Boolean(btn && btn.classList.contains("thebe-status-failed"));
                    }""",
                    timeout=timeout_ms,
                )
                failed_audit = async_page.evaluate(
                    """() => {
                        const runBtn = document.querySelector(".thebelab-run-button");
                        const statusEl = document.querySelector(".thebelab-cell-status");
                        return {
                            runtimeStatus: window.pyodideRuntime.status(),
                            cellStatus: statusEl ? (statusEl.textContent || "").trim() : "",
                            runDisabled: runBtn ? runBtn.disabled : false,
                            runCursor: runBtn ? getComputedStyle(runBtn).cursor : "",
                            runTitle: runBtn ? runBtn.title : ""
                        };
                    }"""
                )
                if failed_audit["runtimeStatus"] != "failed":
                    page_errors.append(
                        f"async_quick_start.html: Expected pyodideRuntime.status() == 'failed', got {failed_audit['runtimeStatus']!r}"
                    )
                if "Runtime initialization failed" not in failed_audit["cellStatus"]:
                    page_errors.append(
                        f"async_quick_start.html: Missing failure diagnostics in .thebelab-cell-status: {failed_audit['cellStatus']!r}"
                    )
                if (
                    not failed_audit["runDisabled"]
                    or failed_audit["runCursor"] == "wait"
                    or "please wait" in failed_audit["runTitle"].lower()
                ):
                    page_errors.append(
                        f"async_quick_start.html: Failed state left waiting cursor/tooltip on Run button: {failed_audit}"
                    )

                async_page.unroute("**/*.whl", _fail_first_wheel_once)
                async_wheel_responses.clear()

                # Retry via launch button and verify full recovery
                async_launch.click()
                _wait_for_pyodide_ready(async_page, timeout_ms, "async_quick_start.html")

                async_ready_label = (async_launch.text_content() or "").strip()
                if LEGACY_BINDER_LABEL_PATTERN.search(async_ready_label):
                    page_errors.append(
                        f"async_quick_start.html: Ready button showed Binder label: '{async_ready_label}'"
                    )
                if async_ready_label not in ("Pyodide (WebAssembly): ready", "Pyodide Ready"):
                    page_errors.append(
                        f"async_quick_start.html: Unexpected ready button text '{async_ready_label}'"
                    )

                for prefix in EXPECTED_WHEEL_PREFIXES:
                    matched_statuses = [
                        status
                        for name, status in async_wheel_responses.items()
                        if name.startswith(prefix)
                    ]
                    if not matched_statuses or matched_statuses[-1] != 200:
                        page_errors.append(
                            f"async_quick_start.html: Expected HTTP 200 via data-content_root for "
                            f"wheel '{prefix}*', observed {async_wheel_responses}"
                        )

                async_cells = async_page.locator(".thebelab-cell").count()
                if async_cells != 1:
                    page_errors.append(
                        f"async_quick_start.html: Expected 1 interactive Python cell, found {async_cells}"
                    )
                else:
                    async_outcome = _run_cell_and_wait(async_page, 0, timeout_ms)
                    if async_outcome["status"] != "Execution completed.":
                        page_errors.append(
                            f"async_quick_start.html cell 0: Expected 'Execution completed.', "
                            f"got '{async_outcome['status']}' (stderr: {async_outcome['stderr']!r})"
                        )
                    if "Traceback (most recent call last)" in async_outcome["stderr"]:
                        page_errors.append(
                            f"async_quick_start.html cell 0: Unexpected traceback:\n"
                            f"{async_outcome['stderr']}"
                        )
                    if "http_request" not in async_outcome["log"]:
                        page_errors.append(
                            f"async_quick_start.html cell 0: Expected neutral JSON telemetry in pre.thebe-log, got {async_outcome['log']!r}"
                        )
                    if async_outcome["stderr"].strip():
                        page_errors.append(
                            f"async_quick_start.html cell 0: Non-error telemetry leaked into danger pre.thebe-stderr: {async_outcome['stderr']!r}"
                        )
                    if (
                        "Demo Oncology Trial (DEMO-STUDY)" not in async_outcome["stdout"]
                        or "Primary Clinical Trial (MY_STUDY)" not in async_outcome["stdout"]
                    ):
                        page_errors.append(
                            f"async_quick_start.html cell 0: Missing expected simulated output, "
                            f"stdout was: {async_outcome['stdout']!r}"
                        )

                if screenshot_dir is not None:
                    async_page.screenshot(
                        path=str(screenshot_dir / "async_quick_start_pyodide.png"),
                        full_page=True,
                    )

            errors.extend(
                _run_tutorial_page_with_retry(
                    playwright_instance,
                    url=f"http://127.0.0.1:{port}/tutorials/async_quick_start.html",
                    timeout_ms=timeout_ms,
                    upstream_cache=upstream_cache,
                    upstream_cache_lock=upstream_cache_lock,
                    verify_fn=_verify_async_quick_start,
                    port=port,
                    init_script=strip_url_root_script,
                )
            )
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

    return errors


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Verify interactive Sphinx Pyodide tutorials in headless Chromium."
    )
    parser.add_argument(
        "--html-dir",
        type=Path,
        default=Path("docs/_build/html"),
        help="Path to built Sphinx HTML directory (default: docs/_build/html)",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=120_000,
        help="Timeout in milliseconds for Pyodide runtime initialization and cell execution",
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run static HTML configuration checks without launching headless Chromium",
    )
    parser.add_argument(
        "--screenshot-dir",
        type=Path,
        default=None,
        help="Optional directory outside the repository to save verification screenshots",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run static and browser verification gates for interactive Pyodide tutorials."""
    args = parse_args(argv)
    print(f"Verifying built tutorial HTML invariants in {args.html_dir}...")
    errors = verify_built_tutorial_html(args.html_dir)

    if not errors and not args.static_only:
        print("Executing interactive tutorial cells in headless Chromium via Pyodide...")
        errors.extend(
            verify_tutorials_in_browser(
                html_dir=args.html_dir,
                timeout_ms=args.timeout_ms,
                screenshot_dir=args.screenshot_dir,
            )
        )

    if errors:
        print(
            f"\nPyodide tutorial verification failed with {len(errors)} error(s):",
            file=sys.stderr,
        )
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("Interactive Pyodide tutorial verification passed successfully (4/4 tutorial cells ok).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
