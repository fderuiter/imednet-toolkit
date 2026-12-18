"""Shared Chromium accessibility harness, static docs server, and resilient wrappers.

Extracted from ``tests/unit/test_docs_accessibility.py`` so individual WCAG audit
suites share a single built HTML directory, HTTP server, and Playwright Chromium
lifecycle while isolating browser contexts and recovering from transient crashes.
"""

from __future__ import annotations

import contextlib
import functools
import lzma
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import unquote, urlsplit

import pytest
from tests.unit.docs_accessibility._helpers import REPO_ROOT

T = TypeVar("T")

DEFAULT_CONTEXT_TIMEOUT_MS = 20_000

CONTRAST_HELPER_JS = """
window.__wcagHelpers = {
    parseRgb(str) {
        if (!str) return null;
        const m = str.match(/rgba?\\(\\s*([0-9.]+)[,\\s]+([0-9.]+)[,\\s]+([0-9.]+)(?:[,/\\s]+([0-9.]+))?\\s*\\)/i);
        if (!m) return null;
        return {
            r: parseFloat(m[1]),
            g: parseFloat(m[2]),
            b: parseFloat(m[3]),
            a: m[4] === undefined ? 1 : parseFloat(m[4])
        };
    },
    blend(fg, bg) {
        const a = fg.a + bg.a * (1 - fg.a);
        if (a === 0) return { r: 255, g: 255, b: 255, a: 1 };
        return {
            r: (fg.r * fg.a + bg.r * bg.a * (1 - fg.a)) / a,
            g: (fg.g * fg.a + bg.g * bg.a * (1 - fg.a)) / a,
            b: (fg.b * fg.a + bg.b * bg.a * (1 - fg.a)) / a,
            a
        };
    },
    effectiveBg(el) {
        const layers = [];
        let cur = el;
        while (cur && cur.nodeType === 1) {
            const cs = getComputedStyle(cur);
            const parsed = this.parseRgb(cs.backgroundColor);
            if (parsed && parsed.a > 0) {
                layers.push(parsed);
                if (parsed.a >= 1) break;
            }
            cur = cur.parentElement;
        }
        let base = { r: 255, g: 255, b: 255, a: 1 };
        for (let i = layers.length - 1; i >= 0; i--) {
            base = this.blend(layers[i], base);
        }
        return base;
    },
    luminance(rgb) {
        const lin = (v) => {
            const s = v / 255;
            return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * lin(rgb.r) + 0.7152 * lin(rgb.g) + 0.0722 * lin(rgb.b);
    },
    ratio(c1, c2) {
        const l1 = this.luminance(c1);
        const l2 = this.luminance(c2);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    },
    elementContrast(el) {
        const bg = this.effectiveBg(el);
        const fgRaw = this.parseRgb(getComputedStyle(el).color);
        const fg = fgRaw && fgRaw.a < 1 ? this.blend(fgRaw, bg) : fgRaw;
        return this.ratio(fg, bg);
    },
    borderContrast(el) {
        const parentBg = this.effectiveBg(el.parentElement || document.body);
        const cs = getComputedStyle(el);
        const sides = [
            ['borderTopStyle', 'borderTopWidth', 'borderTopColor'],
            ['borderRightStyle', 'borderRightWidth', 'borderRightColor'],
            ['borderBottomStyle', 'borderBottomWidth', 'borderBottomColor'],
            ['borderLeftStyle', 'borderLeftWidth', 'borderLeftColor']
        ];
        const ratios = [];
        for (const [styleProp, widthProp, colorProp] of sides) {
            if (cs[styleProp] !== 'none' && parseFloat(cs[widthProp]) > 0) {
                const raw = this.parseRgb(cs[colorProp]);
                if (raw && raw.a > 0) {
                    const bc = raw.a < 1 ? this.blend(raw, parentBg) : raw;
                    ratios.push(this.ratio(bc, parentBg));
                }
            }
        }
        return ratios.length ? Math.min(...ratios) : 0;
    }
};
"""

OUTLINE_HELPER_JS = """
window.__checkToggleOutline = (sel) => {
    const h = window.__wcagHelpers;
    const el = document.querySelector(sel);
    const cs = getComputedStyle(el);
    const oc = h.parseRgb(cs.outlineColor);
    const bg = h.effectiveBg(el);
    return {
        matches: el.matches(':focus-visible'),
        style: cs.outlineStyle,
        width: cs.outlineWidth,
        color: cs.outlineColor,
        contrast: oc ? h.ratio(oc, bg) : 0
    };
};
"""

_STATIC_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".whl": "application/zip",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
}

_TRANSIENT_BROWSER_ERROR_TOKENS = (
    "Page crashed",
    "Target closed",
    "TargetClosedError",
    "Execution context was destroyed",
    "TimeoutError",
)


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


def _single_cpu_affinity_guard() -> contextlib.AbstractContextManager[None]:
    """Pin Chromium subprocesses to one vCPU to prevent inter-core CLOCK_MONOTONIC skew SIGTRAPs."""

    @contextlib.contextmanager
    def _guard() -> Iterator[None]:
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

    return _guard()


def _launch_chromium_for_accessibility(playwright_instance: object) -> object:
    """Launch headless Chromium with CI-safe flags and local binary fallbacks."""
    _ensure_open_file_headroom()
    launch_args = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-features=BackForwardCache",
    ]
    chromium = playwright_instance.chromium  # type: ignore[attr-defined]
    try:
        return chromium.launch(headless=True, args=launch_args)
    except Exception:
        ms_pw_dir = Path.home() / ".cache" / "ms-playwright"
        candidates = [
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
        ]
        for candidate in candidates:
            if shutil.which(candidate) or Path(candidate).is_file():
                return chromium.launch(
                    headless=True,
                    executable_path=candidate,
                    args=launch_args,
                )
        raise


def load_offline_mermaid_js() -> bytes:
    """Decompress and return the vendored offline Mermaid JS bundle."""
    mermaid_xz = REPO_ROOT / "tests" / "fixtures" / "mermaid-10.2.0.min.js.xz"
    assert mermaid_xz.is_file(), f"Offline Mermaid bundle missing: {mermaid_xz}"
    return lzma.decompress(mermaid_xz.read_bytes())


def load_offline_mermaid_esm_js(mermaid_js_bytes: bytes | None = None) -> bytes:
    """Return an ES-module wrapper around the vendored offline Mermaid UMD bundle."""
    base_bytes = load_offline_mermaid_js() if mermaid_js_bytes is None else mermaid_js_bytes
    return base_bytes + b"\nexport default globalThis.mermaid;\n"


def load_offline_axe_js() -> str:
    """Decompress and return the vendored offline axe-core JS source."""
    axe_xz = REPO_ROOT / "tests" / "fixtures" / "axe-4.14.1.min.js.xz"
    assert axe_xz.is_file(), f"Offline axe-core bundle missing: {axe_xz}"
    return lzma.decompress(axe_xz.read_bytes()).decode("utf-8")


def resolve_built_html_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Resolve pre-built Sphinx HTML or build once into a module-scoped temp directory."""
    env_html_dir = os.environ.get("IMEDNET_BUILT_HTML_DIR")
    default_html_dir = REPO_ROOT / "docs" / "_build" / "html"
    if env_html_dir and Path(env_html_dir).is_dir():
        return Path(env_html_dir).resolve()
    if (default_html_dir / "index.html").is_file():
        return default_html_dir.resolve()
    if os.environ.get("IMEDNET_REQUIRE_PLAYWRIGHT") != "1":
        pytest.importorskip("playwright.sync_api")
        pytest.importorskip("sphinx")
    html_dir = (tmp_path_factory.mktemp("docs_html") / "html").resolve()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "sphinx",
            "-b",
            "html",
            "-W",
            "--keep-going",
            str(REPO_ROOT / "docs"),
            str(html_dir),
        ],
        check=True,
        cwd=str(REPO_ROOT),
    )
    return html_dir


def discover_mermaid_diagram_pages() -> list[str]:
    """Return sorted relative HTML paths for docs pages containing Mermaid directives."""
    docs_dir = REPO_ROOT / "docs"
    pages = sorted(
        rst_path.relative_to(docs_dir).with_suffix(".html").as_posix()
        for rst_path in docs_dir.rglob("*.rst")
        if ".. mermaid::" in rst_path.read_text(encoding="utf-8", errors="ignore")
    )
    return pages


def _is_transient_browser_failure(exc: BaseException) -> bool:
    """Return True only for transient Chromium crashes or timeouts, never AssertionError."""
    if isinstance(exc, AssertionError):
        return False
    msg = f"{type(exc).__name__}: {exc}"
    return any(token in msg for token in _TRANSIENT_BROWSER_ERROR_TOKENS)


class _QuietHandler(SimpleHTTPRequestHandler):
    """Static HTTP handler with explicit docs MIME types and suppressed access logs."""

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

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class _QuietHTTPServer(ThreadingHTTPServer):
    """Threaded local HTTP server that ignores harmless client disconnect errors."""

    request_queue_size = 128
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)  # type: ignore[arg-type]


class _ResilientCDPSession:
    """CDP session wrapper that replays Page.enable/Page.setFontSizes on page recovery."""

    def __init__(self, raw_cdp: Any) -> None:
        self._raw_cdp = raw_cdp
        self._replay_commands: list[tuple[str, dict[str, Any] | None]] = []

    def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method in ("Page.enable", "Page.setFontSizes"):
            self._replay_commands.append((method, params))
        if params is None:
            return self._raw_cdp.send(method)
        return self._raw_cdp.send(method, params)

    def rebind(self, raw_ctx: Any, raw_page: Any) -> None:
        self._raw_cdp = raw_ctx.new_cdp_session(raw_page)
        for method, params in self._replay_commands:
            if params is None:
                self._raw_cdp.send(method)
            else:
                self._raw_cdp.send(method, params)

    def detach(self) -> None:
        try:
            self._raw_cdp.detach()
        except Exception:
            return


class _ResilientPage:
    """Page wrapper that transparently recovers from renderer crashes during goto."""

    def __init__(self, ctx_wrapper: _ResilientContext, raw_page: Any) -> None:
        self._ctx_wrapper = ctx_wrapper
        self._raw_page = raw_page
        self._viewport: dict[str, int] | None = None
        self._media_state: dict[str, Any] = {}
        self._listeners: list[tuple[str, Any]] = []
        self._cdp_wrapper: _ResilientCDPSession | None = None

    def on(self, event: str, handler: Any) -> None:
        self._listeners.append((event, handler))
        self._raw_page.on(event, handler)

    def set_viewport_size(self, viewport_size: dict[str, int]) -> None:
        self._viewport = dict(viewport_size)
        self._raw_page.set_viewport_size(viewport_size)

    def emulate_media(self, **kwargs: Any) -> None:
        self._media_state.update(kwargs)
        self._raw_page.emulate_media(**kwargs)

    def goto(self, url: str, **kwargs: Any) -> Any:
        for attempt in range(3):
            try:
                return self._raw_page.goto(url, **kwargs)
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                is_crash = (
                    "Page crashed" in msg or "Target closed" in msg or "TargetClosedError" in msg
                )
                if not is_crash or attempt == 2:
                    raise
                with contextlib.suppress(Exception):
                    self._raw_page.close()
                has_sibling_pages = self._ctx_wrapper.active_page_count() > 1
                try:
                    raw_ctx = self._ctx_wrapper.ensure_raw_context(
                        force_recreate=not has_sibling_pages
                    )
                    self._raw_page = raw_ctx.new_page()
                except Exception:
                    raw_ctx = self._ctx_wrapper.ensure_raw_context(force_recreate=True)
                    self._raw_page = raw_ctx.new_page()
                for ev_name, ev_handler in self._listeners:
                    self._raw_page.on(ev_name, ev_handler)
                if self._viewport is not None:
                    self._raw_page.set_viewport_size(self._viewport)
                if self._media_state:
                    self._raw_page.emulate_media(**self._media_state)
                if self._cdp_wrapper is not None:
                    self._cdp_wrapper.rebind(raw_ctx, self._raw_page)
        return None

    def close(self) -> None:
        self._ctx_wrapper.unregister_page(self)
        try:
            self._raw_page.close()
        except Exception:
            return

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw_page, name)


class _ResilientContext:
    """Browser context wrapper tracking open pages and re-creating crashed contexts."""

    def __init__(
        self,
        raw_ctx: Any,
        *,
        is_browser_connected: Callable[[], bool],
        new_raw_context: Callable[[], Any],
    ) -> None:
        self._raw_ctx = raw_ctx
        self._is_browser_connected = is_browser_connected
        self._new_raw_context = new_raw_context
        self._open_pages: list[_ResilientPage] = []

    def active_page_count(self) -> int:
        return len(self._open_pages)

    def unregister_page(self, page_wrapper: _ResilientPage) -> None:
        if page_wrapper in self._open_pages:
            self._open_pages.remove(page_wrapper)

    def ensure_raw_context(self, *, force_recreate: bool = False) -> Any:
        if force_recreate or not self._is_browser_connected():
            with contextlib.suppress(Exception):
                self._raw_ctx.close()
            self._raw_ctx = self._new_raw_context()
        return self._raw_ctx

    def new_page(self) -> _ResilientPage:
        raw_ctx = self.ensure_raw_context()
        wrapped = _ResilientPage(self, raw_ctx.new_page())
        self._open_pages.append(wrapped)
        return wrapped

    def new_cdp_session(self, page: Any) -> _ResilientCDPSession:
        raw_ctx = self.ensure_raw_context()
        raw_page = page._raw_page if isinstance(page, _ResilientPage) else page  # noqa: SLF001
        cdp = _ResilientCDPSession(raw_ctx.new_cdp_session(raw_page))
        if isinstance(page, _ResilientPage):
            page._cdp_wrapper = cdp  # noqa: SLF001
        return cdp

    def close(self) -> None:
        self._open_pages.clear()
        try:
            self._raw_ctx.close()
        except Exception:
            return


class ChromiumA11yHarness:
    """Module-scoped Chromium accessibility runner with shared server and crash recovery."""

    def __init__(
        self,
        html_dir: Path,
        *,
        default_timeout_ms: int = DEFAULT_CONTEXT_TIMEOUT_MS,
    ) -> None:
        self.html_dir = html_dir.resolve()
        self.default_timeout_ms = default_timeout_ms
        self.contrast_helper_js = CONTRAST_HELPER_JS
        self.outline_helper_js = OUTLINE_HELPER_JS
        self._mermaid_js_bytes = load_offline_mermaid_js()
        self._mermaid_esm_bytes = load_offline_mermaid_esm_js(self._mermaid_js_bytes)
        self.axe_js_source = load_offline_axe_js()

        require_pw = os.environ.get("IMEDNET_REQUIRE_PLAYWRIGHT") == "1"
        if require_pw:
            import playwright.sync_api as sync_pw_mod
        else:
            sync_pw_mod = pytest.importorskip("playwright.sync_api")
        self._sync_playwright = sync_pw_mod.sync_playwright
        self.playwright_timeout_error: type[BaseException] = sync_pw_mod.TimeoutError

        _ensure_open_file_headroom()
        mimetypes.init()
        self._server = _QuietHTTPServer(
            ("127.0.0.1", 0),
            functools.partial(_QuietHandler, directory=str(self.html_dir)),
        )
        self.port: int = int(self._server.server_address[1])
        self._local_origin_prefix = f"http://127.0.0.1:{self.port}/"
        self._asset_cache: dict[Path, tuple[str, bytes]] = {}
        self._server_thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._server_thread.start()

        self._exit_stack = contextlib.ExitStack()
        try:
            self._exit_stack.enter_context(_single_cpu_affinity_guard())
            self._pw = self._exit_stack.enter_context(self._sync_playwright())
            self._browser: Any = _launch_chromium_for_accessibility(self._pw)
            self.context: _ResilientContext = self._new_isolated_context()
        except Exception:
            self._exit_stack.close()
            self._server.shutdown()
            self._server.server_close()
            raise

    def _resolve_local_asset(self, req_url: str) -> tuple[str, bytes] | None:
        rel_path = unquote(urlsplit(req_url).path).lstrip("/")
        candidate = (self.html_dir / rel_path).resolve()
        if not candidate.is_relative_to(self.html_dir):
            return None
        if candidate.is_dir():
            candidate = (candidate / "index.html").resolve()
        cached = self._asset_cache.get(candidate)
        if cached is not None:
            return cached
        if not candidate.is_file():
            return None
        suffix = candidate.suffix.lower()
        content_type = (
            _STATIC_MIME_TYPES.get(suffix)
            or mimetypes.guess_type(candidate.name)[0]
            or "application/octet-stream"
        )
        loaded = (content_type, candidate.read_bytes())
        self._asset_cache[candidate] = loaded
        return loaded

    def _route_handler(self, route: object) -> None:
        req_url = route.request.url  # type: ignore[attr-defined]
        req_path = urlsplit(req_url).path
        if "mermaid" in req_url and req_path.endswith((".js", ".mjs")):
            body = self._mermaid_esm_bytes if req_path.endswith(".mjs") else self._mermaid_js_bytes
            route.fulfill(  # type: ignore[attr-defined]
                status=200,
                content_type="application/javascript; charset=utf-8",
                body=body,
            )
        elif req_url.startswith(self._local_origin_prefix):
            local_asset = self._resolve_local_asset(req_url)
            if local_asset is None:
                route.fulfill(  # type: ignore[attr-defined]
                    status=404,
                    content_type="text/plain; charset=utf-8",
                    body=b"Not Found",
                )
            else:
                content_type, body = local_asset
                route.fulfill(  # type: ignore[attr-defined]
                    status=200,
                    content_type=content_type,
                    body=body,
                )
        elif req_url.startswith(("data:", "blob:")):
            route.continue_()  # type: ignore[attr-defined]
        else:
            route.abort()  # type: ignore[attr-defined]

    def _new_raw_context(self) -> Any:
        if not self._browser.is_connected():
            self._browser = _launch_chromium_for_accessibility(self._pw)
        ctx = self._browser.new_context(viewport={"width": 1280, "height": 900})
        ctx.set_default_timeout(self.default_timeout_ms)
        ctx.route("**/*", self._route_handler)
        return ctx

    def _new_isolated_context(self) -> _ResilientContext:
        return _ResilientContext(
            self._new_raw_context(),
            is_browser_connected=lambda: bool(self._browser.is_connected()),
            new_raw_context=self._new_raw_context,
        )

    def reset_context(self, *, restart_browser: bool = False) -> _ResilientContext:
        """Close the current browser context, optionally restarting Chromium, and return a fresh one."""
        self.context.close()
        if restart_browser or not self._browser.is_connected():
            with contextlib.suppress(Exception):
                self._browser.close()
            self._browser = _launch_chromium_for_accessibility(self._pw)
        self.context = self._new_isolated_context()
        return self.context

    def run_with_browser_recovery(self, step_fn: Callable[[], T]) -> T:
        """Execute a Chromium audit step in an isolated context with transient-crash recovery."""
        self.reset_context()
        try:
            return _run_with_browser_recovery(
                step_fn,
                on_retry=lambda: self.reset_context(restart_browser=True),
            )
        finally:
            self.context.close()

    def close(self) -> None:
        """Tear down context, Chromium browser, CPU affinity guard, and local HTTP server."""
        try:
            with contextlib.suppress(Exception):
                self.context.close()
            with contextlib.suppress(Exception):
                self._browser.close()
        finally:
            try:
                self._exit_stack.close()
            finally:
                self._server.shutdown()
                self._server.server_close()


def _run_with_browser_recovery(
    step_fn: Callable[[], T],
    *,
    on_retry: Callable[[], Any],
    max_attempts: int = 3,
) -> T:
    """Retry transient browser failures via ``on_retry``, never retrying ``AssertionError``."""
    for attempt in range(max_attempts):
        try:
            return step_fn()
        except Exception as exc:
            if not _is_transient_browser_failure(exc) or attempt == max_attempts - 1:
                raise
            on_retry()
    raise AssertionError("Unreachable browser recovery loop exit")
