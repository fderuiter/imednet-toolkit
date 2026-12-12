"""End-to-end Chromium WCAG and diagram accessibility verification for built docs.

Static, CSS, JS, Sphinx translator, and Pyodide unit contracts live in
``tests/unit/docs_accessibility/`` to prevent monolithic merge conflicts.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.unit.docs_accessibility._helpers import (
    REPO_ROOT,
    blend_tint,
    contrast_ratio,
    relative_luminance,
)

__all__ = ["REPO_ROOT", "blend_tint", "contrast_ratio", "relative_luminance"]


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


def _single_cpu_affinity_guard() -> object:
    """Pin Chromium subprocesses to one vCPU to prevent inter-core CLOCK_MONOTONIC skew SIGTRAPs."""
    import contextlib
    import os
    from collections.abc import Iterator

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


@pytest.mark.unit
def test_single_cpu_affinity_guard_pins_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _single_cpu_affinity_guard pins to lowest CPU core and restores original mask on exit."""
    import os

    observed_sets: list[set[int]] = []
    fake_mask = {1, 2, 3}

    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(fake_mask), raising=False)

    def _fake_setaffinity(_pid: int, cpus: set[int]) -> None:
        observed_sets.append(set(cpus))

    monkeypatch.setattr(os, "sched_setaffinity", _fake_setaffinity, raising=False)

    with pytest.raises(RuntimeError, match="boom"), _single_cpu_affinity_guard():  # type: ignore[attr-defined]
        assert observed_sets == [{1}]
        raise RuntimeError("boom")

    assert observed_sets == [{1}, {1, 2, 3}]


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


@pytest.mark.unit
def test_built_html_wcag_and_diagrams_in_chromium(tmp_path: Path) -> None:
    """Verify computed contrast, Mermaid scaling/ARIA, SC 2.5.3 names, and roving tabindex in Chromium."""
    import functools
    import lzma
    import os
    import sys
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    require_pw = os.environ.get("IMEDNET_REQUIRE_PLAYWRIGHT") == "1"
    if require_pw:
        import playwright.sync_api as sync_pw_mod
    else:
        sync_pw_mod = pytest.importorskip("playwright.sync_api")
    sync_playwright = sync_pw_mod.sync_playwright
    playwright_timeout_error = sync_pw_mod.TimeoutError

    mermaid_xz = REPO_ROOT / "tests" / "fixtures" / "mermaid-10.2.0.min.js.xz"
    assert mermaid_xz.is_file(), f"Offline Mermaid bundle missing: {mermaid_xz}"
    mermaid_js_bytes = lzma.decompress(mermaid_xz.read_bytes())

    axe_xz = REPO_ROOT / "tests" / "fixtures" / "axe-4.14.1.min.js.xz"
    assert axe_xz.is_file(), f"Offline axe-core bundle missing: {axe_xz}"
    axe_js_source = lzma.decompress(axe_xz.read_bytes()).decode("utf-8")

    env_html_dir = os.environ.get("IMEDNET_BUILT_HTML_DIR")
    default_html_dir = REPO_ROOT / "docs" / "_build" / "html"
    if env_html_dir and Path(env_html_dir).is_dir():
        html_dir = Path(env_html_dir).resolve()
    elif (default_html_dir / "index.html").is_file():
        html_dir = default_html_dir.resolve()
    else:
        html_dir = (tmp_path / "html").resolve()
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

    class _HeadingRoleAuditParser:
        """Scan built HTML files for [role='heading'] elements and validate aria-level."""

        @staticmethod
        def audit_directory(
            root_dir: Path,
        ) -> tuple[int, list[str], dict[str, list[tuple[str, str | None]]], dict[str, int]]:
            from html.parser import HTMLParser

            class _Parser(HTMLParser):
                def __init__(self) -> None:
                    super().__init__()
                    self.headings: list[tuple[str, str | None, str]] = []
                    self.h1_count: int = 0
                    self._stack: list[tuple[str, set[str]]] = []

                def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                    attr_map = dict(attrs)
                    classes = set((attr_map.get("class") or "").split())
                    if tag == "h1":
                        self.h1_count += 1
                    if attr_map.get("role") == "heading":
                        in_sidebar = any("sidebar-tree" in c for _, c in self._stack)
                        in_toctree = any("toctree-wrapper" in c for _, c in self._stack)
                        is_card_rubric = bool(classes & {"role-card-title", "diataxis-card-title"})
                        zone = (
                            "sidebar-tree"
                            if in_sidebar
                            else (
                                "toctree-wrapper"
                                if in_toctree
                                else ("card-rubric" if is_card_rubric else "other")
                            )
                        )
                        self.headings.append((zone, attr_map.get("aria-level"), tag))
                    self._stack.append((tag, classes))

                def handle_endtag(self, tag: str) -> None:
                    for idx in range(len(self._stack) - 1, -1, -1):
                        if self._stack[idx][0] == tag:
                            del self._stack[idx:]
                            break

            total_headings = 0
            violations: list[str] = []
            by_page: dict[str, list[tuple[str, str | None]]] = {}
            h1_counts: dict[str, int] = {}
            valid_levels = {"1", "2", "3", "4", "5", "6"}

            for html_file in sorted(root_dir.rglob("*.html")):
                rel = html_file.relative_to(root_dir).as_posix()
                parser = _Parser()
                parser.feed(html_file.read_text(encoding="utf-8", errors="ignore"))
                by_page[rel] = [(zone, lvl) for zone, lvl, _tag in parser.headings]
                h1_counts[rel] = parser.h1_count
                for zone, lvl, tag in parser.headings:
                    total_headings += 1
                    if lvl not in valid_levels:
                        violations.append(
                            f"{rel}: <{tag} role='heading'> in {zone} has invalid aria-level={lvl!r}"
                        )
                    elif zone == "sidebar-tree" and lvl != "2":
                        violations.append(
                            f"{rel}: .sidebar-tree heading expected aria-level='2', got {lvl!r}"
                        )
            return total_headings, violations, by_page, h1_counts

    total_role_headings, heading_violations, page_headings, page_h1_counts = (
        _HeadingRoleAuditParser.audit_directory(html_dir)
    )
    assert total_role_headings > 0, (
        "Expected captioned toctree [role='heading'] nodes in built HTML"
    )
    assert heading_violations == [], (
        "Invalid or missing aria-level on [role='heading'] elements:\n"
        + "\n".join(heading_violations[:25])
    )
    assert page_h1_counts.get("index.html") == 1, (
        f"Expected exactly one <h1> on index.html, got {page_h1_counts.get('index.html')}"
    )
    idx_card_levels = [
        lvl for zone, lvl in page_headings.get("index.html", []) if zone == "card-rubric"
    ]
    assert idx_card_levels == ["3"] * 7, (
        f"Expected seven aria-level='3' card headings on index.html, got {idx_card_levels}"
    )
    not_found_card_levels = [
        lvl for zone, lvl in page_headings.get("404.html", []) if zone == "card-rubric"
    ]
    assert not_found_card_levels == ["3"] * 3, (
        f"Expected three aria-level='3' card headings on 404.html, got {not_found_card_levels}"
    )
    idx_wrapper_levels = [
        lvl for zone, lvl in page_headings.get("index.html", []) if zone == "toctree-wrapper"
    ]
    assert idx_wrapper_levels == [], (
        f"Expected zero inline toctree captions on index.html (all five toctrees are :hidden:), got {idx_wrapper_levels}"
    )
    idx_sidebar_levels = [
        lvl for zone, lvl in page_headings.get("index.html", []) if zone == "sidebar-tree"
    ]
    assert idx_sidebar_levels == ["2", "2", "2", "2", "2"], (
        f"Expected five aria-level='2' sidebar toctree captions on index.html, got {idx_sidebar_levels}"
    )
    contrib_wrapper_levels = [
        lvl
        for zone, lvl in page_headings.get("reference/contributing.html", [])
        if zone == "toctree-wrapper"
    ]
    assert contrib_wrapper_levels == [], (
        f"Expected zero duplicate toctree captions on reference/contributing.html, got {contrib_wrapper_levels}"
    )
    contrib_sidebar_levels = [
        lvl
        for zone, lvl in page_headings.get("reference/contributing.html", [])
        if zone == "sidebar-tree"
    ]
    assert contrib_sidebar_levels == ["2", "2", "2", "2", "2"], (
        f"Expected five aria-level='2' sidebar toctree captions on reference/contributing.html, got {contrib_sidebar_levels}"
    )

    import mimetypes

    _ensure_open_file_headroom()
    mimetypes.init()

    class _QuietHandler(SimpleHTTPRequestHandler):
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
        request_queue_size = 128
        daemon_threads = True

        def handle_error(self, request: object, client_address: object) -> None:
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)  # type: ignore[arg-type]

    server = _QuietHTTPServer(
        ("127.0.0.1", 0),
        functools.partial(_QuietHandler, directory=str(html_dir)),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    contrast_helper_js = """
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

    try:
        with _single_cpu_affinity_guard(), sync_playwright() as pw:  # type: ignore[attr-defined]
            browser = _launch_chromium_for_accessibility(pw)
            try:
                from typing import Any
                from urllib.parse import unquote, urlsplit

                resolved_html_dir = html_dir.resolve()
                local_origin_prefix = f"http://127.0.0.1:{port}/"
                static_mime_types: dict[str, str] = {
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
                asset_cache: dict[Path, tuple[str, bytes]] = {}

                def _resolve_local_asset(req_url: str) -> tuple[str, bytes] | None:
                    rel_path = unquote(urlsplit(req_url).path).lstrip("/")
                    candidate = (resolved_html_dir / rel_path).resolve()
                    if not candidate.is_relative_to(resolved_html_dir):
                        return None
                    if candidate.is_dir():
                        candidate = (candidate / "index.html").resolve()
                    cached = asset_cache.get(candidate)
                    if cached is not None:
                        return cached
                    if not candidate.is_file():
                        return None
                    suffix = candidate.suffix.lower()
                    content_type = (
                        static_mime_types.get(suffix)
                        or mimetypes.guess_type(candidate.name)[0]
                        or "application/octet-stream"
                    )
                    loaded = (content_type, candidate.read_bytes())
                    asset_cache[candidate] = loaded
                    return loaded

                def _route_handler(route: object) -> None:
                    req_url = route.request.url  # type: ignore[attr-defined]
                    if "mermaid" in req_url and req_url.endswith(".js"):
                        route.fulfill(  # type: ignore[attr-defined]
                            status=200,
                            content_type="application/javascript; charset=utf-8",
                            body=mermaid_js_bytes,
                        )
                    elif req_url.startswith(local_origin_prefix):
                        local_asset = _resolve_local_asset(req_url)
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

                def _new_raw_context() -> Any:
                    nonlocal browser
                    if not browser.is_connected():  # type: ignore[attr-defined]
                        browser = _launch_chromium_for_accessibility(pw)
                    ctx = browser.new_context(viewport={"width": 1280, "height": 900})  # type: ignore[attr-defined]
                    ctx.set_default_timeout(10_000)
                    ctx.route("**/*", _route_handler)
                    return ctx

                class _ResilientCDPSession:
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
                    def __init__(self, ctx_wrapper: Any, raw_page: Any) -> None:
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
                                    "Page crashed" in msg
                                    or "Target closed" in msg
                                    or "TargetClosedError" in msg
                                )
                                if not is_crash or attempt == 2:
                                    raise
                                try:
                                    self._raw_page.close()
                                except Exception:
                                    pass
                                has_sibling_pages = self._ctx_wrapper.active_page_count() > 1
                                try:
                                    raw_ctx = self._ctx_wrapper.ensure_raw_context(
                                        force_recreate=not has_sibling_pages
                                    )
                                    self._raw_page = raw_ctx.new_page()
                                except Exception:
                                    raw_ctx = self._ctx_wrapper.ensure_raw_context(
                                        force_recreate=True
                                    )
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
                    def __init__(self, raw_ctx: Any) -> None:
                        self._raw_ctx = raw_ctx
                        self._open_pages: list[_ResilientPage] = []

                    def active_page_count(self) -> int:
                        return len(self._open_pages)

                    def unregister_page(self, page_wrapper: _ResilientPage) -> None:
                        if page_wrapper in self._open_pages:
                            self._open_pages.remove(page_wrapper)

                    def ensure_raw_context(self, *, force_recreate: bool = False) -> Any:
                        if force_recreate or not browser.is_connected():  # type: ignore[attr-defined]
                            try:
                                self._raw_ctx.close()
                            except Exception:
                                pass
                            self._raw_ctx = _new_raw_context()
                        return self._raw_ctx

                    def new_page(self) -> _ResilientPage:
                        raw_ctx = self.ensure_raw_context()
                        wrapped = _ResilientPage(self, raw_ctx.new_page())
                        self._open_pages.append(wrapped)
                        return wrapped

                    def new_cdp_session(self, page: Any) -> _ResilientCDPSession:
                        raw_ctx = self.ensure_raw_context()
                        raw_page = page._raw_page if isinstance(page, _ResilientPage) else page
                        cdp = _ResilientCDPSession(raw_ctx.new_cdp_session(raw_page))
                        if isinstance(page, _ResilientPage):
                            page._cdp_wrapper = cdp
                        return cdp

                    def close(self) -> None:
                        self._open_pages.clear()
                        try:
                            self._raw_ctx.close()
                        except Exception:
                            return

                def _new_isolated_context() -> _ResilientContext:
                    return _ResilientContext(_new_raw_context())

                context: Any = _new_isolated_context()

                def _reset_context(*, restart_browser: bool = False) -> Any:
                    nonlocal browser, context
                    context.close()
                    if restart_browser or not browser.is_connected():  # type: ignore[attr-defined]
                        try:
                            browser.close()  # type: ignore[attr-defined]
                        except Exception:
                            pass
                        browser = _launch_chromium_for_accessibility(pw)
                    context = _new_isolated_context()
                    return context

                def _is_transient_browser_failure(exc: BaseException) -> bool:
                    if isinstance(exc, AssertionError):
                        return False
                    msg = f"{type(exc).__name__}: {exc}"
                    return any(
                        token in msg
                        for token in (
                            "Page crashed",
                            "Target closed",
                            "TargetClosedError",
                            "Execution context was destroyed",
                            "TimeoutError",
                        )
                    )

                def _run_with_browser_recovery(step_fn: Any) -> Any:
                    for attempt in range(3):
                        try:
                            return step_fn()
                        except Exception as exc:
                            if not _is_transient_browser_failure(exc) or attempt == 2:
                                raise
                            _reset_context(restart_browser=True)
                    return None

                # --------------------------------------------------------------
                # 1. Pyodide controls: light, dark, prefers-contrast, forced-colors
                # --------------------------------------------------------------
                def _audit_pyodide_controls_on_quick_start() -> None:
                    tut_page = context.new_page()
                    try:
                        tut_page.goto(
                            f"http://127.0.0.1:{port}/tutorials/quick_start.html",
                            wait_until="load",
                        )
                        tut_page.add_script_tag(content=contrast_helper_js)

                        pre_transform_scroll_height = int(
                            tut_page.evaluate("() => document.documentElement.scrollHeight")
                        )

                        # Prepend synthetic sphinx-thebe.css hover rule before custom.css to verify override
                        tut_page.evaluate(
                            """() => {
                                window.__tutUnhandledRejections = [];
                                window.addEventListener('unhandledrejection', (ev) => {
                                    ev.preventDefault();
                                    window.__tutUnhandledRejections.push(String(ev.reason));
                                });

                                window.pyodideRuntime.transformCodeCells();

                                const legacy = document.createElement('style');
                                legacy.id = 'legacy-sphinx-thebe-sim';
                                legacy.textContent = '.thebelab-button:hover { background-color: #fcfcfc; color: #333333; }';
                                document.head.insertBefore(legacy, document.head.firstChild);

                                const launch = document.querySelector('.thebe-launch-button');
                                launch.classList.add('thebelab-button');

                                const readyClone = launch.cloneNode(true);
                                readyClone.id = 'test-ready-launch-btn';
                                launch.parentElement.appendChild(readyClone);
                                window.pyodideRuntime.updateLaunchButtons('ready', 'Pyodide (WebAssembly): ready');

                                // Keep original launch button in initial idle state while readyClone stays ready
                                launch.classList.remove('thebe-status-ready');
                                launch.textContent = 'Activate Interactive Runtime';

                                document.querySelectorAll('.thebelab-run-button').forEach((b) => {
                                    b.disabled = false;
                                });
                                document.querySelectorAll('.thebelab-cell-status').forEach((s) => {
                                    s.textContent = 'Execution completed.';
                                });

                                const firstOutput = document.querySelector('#thebe-codecell-0 .thebe-output-area');
                                if (firstOutput) {
                                    firstOutput.innerHTML = '';
                                    const logPre = document.createElement('pre');
                                    logPre.className = 'thebe-log';
                                    logPre.textContent = '{"message": "http_request", "status_code": 200}';
                                    const outPre = document.createElement('pre');
                                    outPre.className = 'thebe-stdout';
                                    outPre.textContent = "[Study(study_key='DEMO-STUDY')]";
                                    const errPre = document.createElement('pre');
                                    errPre.className = 'thebe-stderr';
                                    errPre.textContent = 'ValueError: invalid configuration';
                                    firstOutput.appendChild(logPre);
                                    firstOutput.appendChild(outPre);
                                    firstOutput.appendChild(errPre);
                                }
                            }"""
                        )

                        post_transform_scroll_height = int(
                            tut_page.evaluate("() => document.documentElement.scrollHeight")
                        )
                        assert pre_transform_scroll_height - post_transform_scroll_height <= 150, (
                            f"quick_start.html scrollHeight collapsed on cell transform: "
                            f"{pre_transform_scroll_height} -> {post_transform_scroll_height}"
                        )

                        cell_geometry = tut_page.evaluate(
                            """() => {
                                return Array.from(document.querySelectorAll('.thebelab-cell')).map((cell) => {
                                    const cs = getComputedStyle(cell);
                                    const innerWidth =
                                        cell.clientWidth -
                                        (parseFloat(cs.paddingLeft) || 0) -
                                        (parseFloat(cs.paddingRight) || 0);
                                    const hl = cell.querySelector(':scope > .highlight');
                                    const edRect = cell.querySelector('.thebe-editor').getBoundingClientRect();
                                    const ctrlRect = cell.querySelector('.thebelab-controls').getBoundingClientRect();
                                    return {
                                        display: cs.display,
                                        highlightHidden: !hl || hl.getClientRects().length === 0,
                                        innerWidth,
                                        editorWidth: edRect.width,
                                        controlsBelowEditor: ctrlRect.top >= edRect.bottom - 1
                                    };
                                });
                            }"""
                        )
                        assert len(cell_geometry) == 3
                        for c_geom in cell_geometry:
                            assert c_geom["display"] == "block"
                            assert c_geom["highlightHidden"] is True
                            assert c_geom["editorWidth"] >= c_geom["innerWidth"] - 4
                            assert c_geom["editorWidth"] >= 400
                            assert c_geom["controlsBelowEditor"] is True

                        # Verify 320px narrow viewport wraps .thebelab-controls cleanly without squeeze
                        tut_page.set_viewport_size({"width": 320, "height": 800})
                        narrow_cell_geom = tut_page.evaluate(
                            """() => {
                                const cell = document.getElementById('thebe-codecell-0');
                                const cs = getComputedStyle(cell);
                                const innerWidth =
                                    cell.clientWidth -
                                    (parseFloat(cs.paddingLeft) || 0) -
                                    (parseFloat(cs.paddingRight) || 0);
                                const edRect = cell.querySelector('.thebe-editor').getBoundingClientRect();
                                const controls = cell.querySelector('.thebelab-controls');
                                return {
                                    innerWidth,
                                    editorWidth: edRect.width,
                                    flexWrap: getComputedStyle(controls).flexWrap,
                                    overflows: controls.scrollWidth > controls.clientWidth + 1
                                };
                            }"""
                        )
                        assert narrow_cell_geom["flexWrap"] == "wrap"
                        assert narrow_cell_geom["overflows"] is False
                        assert narrow_cell_geom["editorWidth"] >= narrow_cell_geom["innerWidth"] - 4
                        assert narrow_cell_geom["editorWidth"] >= 200
                        tut_page.set_viewport_size({"width": 1280, "height": 900})

                        for theme in ("light", "dark"):
                            tut_page.evaluate(
                                f"document.body.setAttribute('data-theme', '{theme}')"
                            )
                            run_btn = tut_page.locator(".thebelab-run-button").first
                            run_btn.hover()
                            ratios = tut_page.evaluate(
                                """() => {
                                    const h = window.__wcagHelpers;
                                    const launch = document.querySelector('.thebe-launch-button:not(.thebe-status-ready)');
                                    const ready = document.getElementById('test-ready-launch-btn');
                                    const statusSpan = ready.querySelector('span.status');
                                    const runBtn = document.querySelector('.thebelab-run-button');
                                    const resetBtn = document.querySelector('.thebelab-reset-button');
                                    const copyBtn = document.querySelector('.thebelab-copy-button');
                                    const logEl = document.querySelector('#thebe-codecell-0 .thebe-log');
                                    const outEl = document.querySelector('#thebe-codecell-0 .thebe-stdout');
                                    const errEl = document.querySelector('#thebe-codecell-0 .thebe-stderr');
                                    return {
                                        launch: h.elementContrast(launch),
                                        ready: h.elementContrast(ready),
                                        statusSpan: h.elementContrast(statusSpan),
                                        runHover: h.elementContrast(runBtn),
                                        resetBtn: h.elementContrast(resetBtn),
                                        copyBtn: h.elementContrast(copyBtn),
                                        logBlock: h.elementContrast(logEl),
                                        stdoutBlock: h.elementContrast(outEl),
                                        stderrBlock: h.elementContrast(errEl),
                                        logColor: getComputedStyle(logEl).color,
                                        errColor: getComputedStyle(errEl).color
                                    };
                                }"""
                            )
                            assert ratios["logColor"] != ratios["errColor"], (
                                f"{theme} mode .thebe-log color {ratios['logColor']} matched danger .thebe-stderr"
                            )
                            for ctrl_name, val in ratios.items():
                                if ctrl_name in ("logColor", "errColor"):
                                    continue
                                assert val >= 4.5, (
                                    f"{theme} mode {ctrl_name} contrast {val:.2f}:1 < 4.5:1"
                                )

                            border_ratios = tut_page.evaluate(
                                """() => {
                                    const h = window.__wcagHelpers;
                                    return {
                                        thebeEditor: h.borderContrast(document.querySelector('.thebe-editor')),
                                        clearBtn: h.borderContrast(document.querySelector('.thebelab-clear-button')),
                                        resetBtn: h.borderContrast(document.querySelector('.thebelab-reset-button')),
                                        copyBtn: h.borderContrast(document.querySelector('.thebelab-copy-button'))
                                    };
                                }"""
                            )
                            for ctrl_name, b_ratio in border_ratios.items():
                                assert b_ratio >= 3.0, (
                                    f"{theme} mode {ctrl_name} border-vs-parent contrast "
                                    f"{b_ratio:.2f}:1 < 3.0:1 (WCAG 2.2 SC 1.4.11)"
                                )

                            tut_page.locator(".thebelab-reset-button").first.hover()
                            reset_hover_ratio = tut_page.evaluate(
                                "() => window.__wcagHelpers.elementContrast(document.querySelector('.thebelab-reset-button'))"
                            )
                            assert reset_hover_ratio >= 4.5
                            tut_page.locator(".thebelab-copy-button").first.hover()
                            copy_hover_ratio = tut_page.evaluate(
                                "() => window.__wcagHelpers.elementContrast(document.querySelector('.thebelab-copy-button'))"
                            )
                            assert copy_hover_ratio >= 4.5

                        # Verify .thebe-editor:focus-visible renders a 2px solid outline
                        editor_loc = tut_page.locator(".thebe-editor").first
                        editor_loc.focus()
                        tut_page.keyboard.press("Shift")
                        focus_outline = tut_page.evaluate(
                            """() => {
                                const ed = document.querySelector('.thebe-editor');
                                const cs = getComputedStyle(ed);
                                return { style: cs.outlineStyle, width: cs.outlineWidth, matches: ed.matches(':focus-visible') };
                            }"""
                        )
                        assert focus_outline["matches"] is True
                        assert focus_outline["style"] == "solid"
                        assert focus_outline["width"] == "2px"

                        # Verify @media (prefers-contrast: more) reaches >= 7:1 across auto, light, and dark
                        # on UI controls AND div.highlight syntax tokens
                        tut_page.emulate_media(contrast="more")
                        for color_scheme, theme_attr in (
                            ("light", "auto"),
                            ("dark", "auto"),
                            ("light", "light"),
                            ("dark", "dark"),
                        ):
                            tut_page.emulate_media(contrast="more", color_scheme=color_scheme)
                            tut_page.evaluate(
                                f"document.body.setAttribute('data-theme', '{theme_attr}')"
                            )
                            tut_page.locator(".thebelab-run-button").first.hover()
                            hc_ratios = tut_page.evaluate(
                                """() => {
                                    const h = window.__wcagHelpers;
                                    const tokenRatios = [];
                                    document.querySelectorAll('div.highlight').forEach((hl) => {
                                        if (hl.getClientRects().length === 0) return;
                                        const pre = hl.querySelector('pre');
                                        if (pre) tokenRatios.push(h.elementContrast(pre));
                                        hl.querySelectorAll('span[class]').forEach((sp) => {
                                            if (!(sp.textContent || '').trim()) return;
                                            tokenRatios.push(h.elementContrast(sp));
                                        });
                                    });
                                    return {
                                        launch: h.elementContrast(document.querySelector('.thebe-launch-button:not(.thebe-status-ready)')),
                                        ready: h.elementContrast(document.getElementById('test-ready-launch-btn')),
                                        statusSpan: h.elementContrast(document.querySelector('#test-ready-launch-btn span.status')),
                                        runHover: h.elementContrast(document.querySelector('.thebelab-run-button')),
                                        resetBtn: h.elementContrast(document.querySelector('.thebelab-reset-button')),
                                        copyBtn: h.elementContrast(document.querySelector('.thebelab-copy-button')),
                                        logBlock: h.elementContrast(document.querySelector('#thebe-codecell-0 .thebe-log')),
                                        stderrBlock: h.elementContrast(document.querySelector('#thebe-codecell-0 .thebe-stderr')),
                                        cellStatus: h.elementContrast(document.querySelector('.thebelab-cell-status')),
                                        minHighlightToken: tokenRatios.length ? Math.min(...tokenRatios) : 0,
                                        tokenCount: tokenRatios.length,
                                        logColor: getComputedStyle(document.querySelector('#thebe-codecell-0 .thebe-log')).color,
                                        errColor: getComputedStyle(document.querySelector('#thebe-codecell-0 .thebe-stderr')).color
                                    };
                                }"""
                            )
                            assert hc_ratios["tokenCount"] > 0
                            assert hc_ratios["logColor"] != hc_ratios["errColor"]
                            for ctrl_name, val in hc_ratios.items():
                                if ctrl_name in ("tokenCount", "logColor", "errColor"):
                                    continue
                                assert val >= 7.0, (
                                    f"prefers-contrast: more (scheme={color_scheme}, data-theme={theme_attr}) "
                                    f"{ctrl_name} contrast {val:.2f}:1 < 7.0:1"
                                )
                        tut_page.emulate_media(contrast="no-preference", color_scheme="light")

                        # Verify @media (forced-colors: active) preserves button, log, stderr borders & focus rings
                        tut_page.emulate_media(forced_colors="active")
                        editor_loc.focus()
                        fc_styles = tut_page.evaluate(
                            """() => {
                                const btn = getComputedStyle(document.querySelector('.thebelab-run-button'));
                                const resetCs = getComputedStyle(document.querySelector('.thebelab-reset-button'));
                                const copyCs = getComputedStyle(document.querySelector('.thebelab-copy-button'));
                                const logCs = getComputedStyle(document.querySelector('#thebe-codecell-0 .thebe-log'));
                                const errCs = getComputedStyle(document.querySelector('#thebe-codecell-0 .thebe-stderr'));
                                const ed = getComputedStyle(document.querySelector('.thebe-editor'));
                                return {
                                    btnBorderStyle: btn.borderTopStyle,
                                    btnBorderWidth: parseFloat(btn.borderTopWidth),
                                    resetBorderWidth: parseFloat(resetCs.borderTopWidth),
                                    copyBorderWidth: parseFloat(copyCs.borderTopWidth),
                                    logBorderStyle: logCs.borderTopStyle,
                                    logBorderWidth: parseFloat(logCs.borderTopWidth),
                                    errBorderStyle: errCs.borderTopStyle,
                                    errBorderWidth: parseFloat(errCs.borderTopWidth),
                                    errBorderLeftWidth: parseFloat(errCs.borderLeftWidth),
                                    edOutlineStyle: ed.outlineStyle,
                                    edOutlineWidth: ed.outlineWidth
                                };
                            }"""
                        )
                        assert fc_styles["btnBorderStyle"] == "solid"
                        assert fc_styles["btnBorderWidth"] >= 1.0
                        assert fc_styles["resetBorderWidth"] >= 1.0
                        assert fc_styles["copyBorderWidth"] >= 1.0
                        assert fc_styles["logBorderStyle"] == "solid"
                        assert fc_styles["logBorderWidth"] >= 1.0
                        assert fc_styles["errBorderStyle"] == "solid"
                        assert fc_styles["errBorderWidth"] >= 2.0
                        assert fc_styles["errBorderLeftWidth"] >= 4.0
                        assert fc_styles["edOutlineStyle"] == "solid"
                        assert fc_styles["edOutlineWidth"] == "2px"
                        tut_page.emulate_media(forced_colors="none")

                        # Verify Copy denial fallback, Reset restoration, and failed-startup retry recovery
                        orig_code0 = tut_page.locator(
                            "#thebe-codecell-0 .thebe-editor"
                        ).input_value()
                        tut_page.locator("#thebe-codecell-0 .thebe-editor").fill("x = 123")
                        tut_page.evaluate(
                            """() => {
                                Object.defineProperty(navigator, 'clipboard', {
                                    configurable: true,
                                    value: {
                                        writeText: () => Promise.reject(new DOMException('Denied', 'NotAllowedError'))
                                    }
                                });
                            }"""
                        )
                        tut_page.locator("#thebe-codecell-0 .thebelab-copy-button").click()
                        tut_page.wait_for_function(
                            """() => (document.querySelector('#thebe-codecell-0 .thebelab-cell-status').textContent || '').includes('Clipboard access denied')"""
                        )
                        tut_page.locator("#thebe-codecell-0 .thebelab-reset-button").click()
                        assert (
                            tut_page.locator("#thebe-codecell-0 .thebe-editor").input_value()
                            == orig_code0
                        )
                        assert (
                            tut_page.evaluate(
                                "() => document.querySelector('#thebe-codecell-0 .thebe-output-area').innerHTML"
                            )
                            == ""
                        )

                        # Simulate worker startup failure and retry recovery via launch button
                        tut_page.evaluate(
                            """() => {
                                window.scrollTo(0, 0);
                                document.getElementById('test-ready-launch-btn')?.remove();
                                let attempt = 0;
                                window.Worker = function () {
                                    attempt += 1;
                                    const self = this;
                                    this.terminate = () => {};
                                    this.postMessage = (msg) => {
                                        if (msg && msg.type === 'init') {
                                            setTimeout(() => {
                                                if (attempt === 1) {
                                                    self.onmessage?.({
                                                        data: { type: 'status', status: 'failed', message: 'Network offline' }
                                                    });
                                                } else {
                                                    self.onmessage?.({
                                                        data: { type: 'status', status: 'ready', message: 'ok' }
                                                    });
                                                }
                                            }, 10);
                                        }
                                    };
                                };
                            }"""
                        )
                        tut_page.locator(".thebe-launch-button").first.click()
                        tut_page.wait_for_function(
                            "() => window.pyodideRuntime.status() === 'failed'"
                        )
                        fail_ui = tut_page.evaluate(
                            """() => {
                                const runBtn = document.querySelector('#thebe-codecell-0 .thebelab-run-button');
                                return {
                                    statusText: document.querySelector('#thebe-codecell-0 .thebelab-cell-status').textContent || '',
                                    cursor: getComputedStyle(runBtn).cursor,
                                    title: runBtn.title,
                                    unhandled: window.__tutUnhandledRejections
                                };
                            }"""
                        )
                        assert "Network offline" in fail_ui["statusText"]
                        assert fail_ui["cursor"] != "wait"
                        assert "please wait" not in fail_ui["title"].lower()
                        assert fail_ui["unhandled"] == []

                        tut_page.locator(".thebe-launch-button").first.click()
                        tut_page.wait_for_function(
                            "() => window.pyodideRuntime.status() === 'ready'"
                        )
                        assert (
                            tut_page.evaluate(
                                "() => document.querySelector('#thebe-codecell-0 .thebelab-run-button').disabled"
                            )
                            is False
                        )
                    finally:
                        tut_page.close()

                _run_with_browser_recovery(_audit_pyodide_controls_on_quick_start)

                # --------------------------------------------------------------
                # 2. All 15 Mermaid diagrams: <title>, ARIA, dark contrast, 375px >= 12px
                # --------------------------------------------------------------
                diagram_pages = sorted(
                    p.relative_to(html_dir).as_posix()
                    for p in html_dir.rglob("*.html")
                    if 'class="mermaid"' in p.read_text(encoding="utf-8", errors="ignore")
                )
                rendered_diagram_count = 0
                overflowing_mobile_regions = 0

                for rel_url in diagram_pages:

                    def _audit_single_diagram_page(
                        _rel_url: str = rel_url,
                    ) -> tuple[int, int]:
                        _reset_context()
                        diag_page = context.new_page()
                        page_diagrams = 0
                        page_overflowing = 0
                        try:
                            diag_page.set_viewport_size({"width": 1280, "height": 900})
                            diag_page.goto(
                                f"http://127.0.0.1:{port}/{_rel_url}",
                                wait_until="load",
                            )
                            diag_page.wait_for_function(
                                "() => Array.from(document.querySelectorAll('.mermaid')).every(m => m.querySelector('svg'))"
                            )
                            diag_page.add_script_tag(content=contrast_helper_js)

                            # Switch to dark mode dynamically (zero JS re-render) and inspect contrast & titles
                            diag_page.evaluate("document.body.setAttribute('data-theme', 'dark')")
                            diag_page.wait_for_timeout(50)

                            dark_audit = diag_page.evaluate(
                                """() => {
                                    const h = window.__wcagHelpers;
                                    const results = [];
                                    document.querySelectorAll('.mermaid').forEach((container, idx) => {
                                        const svg = container.querySelector('svg');
                                        const titleEl = svg ? svg.querySelector('title') : null;
                                        const ariaLabel = svg ? svg.getAttribute('aria-label') : null;
                                        const hasError = !!(svg && svg.querySelector('.error-icon'));

                                        const containerBg = h.effectiveBg(container);
                                        const nodeBgSample = svg.querySelector('.node rect, .node polygon, .node circle, rect.actor');
                                        const nodeBg = nodeBgSample ? h.parseRgb(getComputedStyle(nodeBgSample).fill) : containerBg;

                                        let minTextContrast = Infinity;
                                        svg.querySelectorAll('.nodeLabel, text.actor > tspan, .messageText, .loopText > tspan, .labelText > tspan').forEach((t) => {
                                            if (!(t.textContent || '').trim()) return;
                                            const cs = getComputedStyle(t);
                                            const fg = h.parseRgb(cs.color) || h.parseRgb(cs.fill);
                                            if (!fg) return;
                                            const isInsideBox = !!(t.closest('.node') || t.closest('text.actor') || t.classList.contains('labelText'));
                                            const bg = isInsideBox && nodeBg ? nodeBg : containerBg;
                                            minTextContrast = Math.min(minTextContrast, h.ratio(fg, bg));
                                        });

                                        svg.querySelectorAll('text.noteText, text.noteText > tspan').forEach((nt) => {
                                            if (!(nt.textContent || '').trim()) return;
                                            const noteRect = svg.querySelector('rect.note');
                                            const bg = noteRect ? h.parseRgb(getComputedStyle(noteRect).fill) : containerBg;
                                            const fg = h.parseRgb(getComputedStyle(nt).fill);
                                            if (fg && bg) {
                                                minTextContrast = Math.min(minTextContrast, h.ratio(fg, bg));
                                            }
                                        });

                                        svg.querySelectorAll('.edgeLabel span, .edgeLabel').forEach((el) => {
                                            if (!(el.textContent || '').trim()) return;
                                            const bg = h.effectiveBg(el);
                                            const fg = h.parseRgb(getComputedStyle(el).color);
                                            if (fg && bg) {
                                                minTextContrast = Math.min(minTextContrast, h.ratio(fg, bg));
                                            }
                                        });

                                        let minStrokeContrast = Infinity;
                                        svg.querySelectorAll('.node rect, .node polygon, rect.actor, .edgePath .path, .flowchart-link, line[id^="actor"], .messageLine0, .messageLine1').forEach((s) => {
                                            const stroke = h.parseRgb(getComputedStyle(s).stroke);
                                            if (stroke && stroke.a > 0) {
                                                minStrokeContrast = Math.min(minStrokeContrast, h.ratio(stroke, containerBg));
                                            }
                                        });

                                        results.push({
                                            idx,
                                            hasError,
                                            title: titleEl ? titleEl.textContent.trim() : '',
                                            ariaLabel: ariaLabel || '',
                                            minTextContrast,
                                            minStrokeContrast
                                        });
                                    });
                                    return results;
                                }"""
                            )

                            for item in dark_audit:
                                page_diagrams += 1
                                assert item["hasError"] is False, (
                                    f"{_rel_url} diagram {item['idx']} failed to parse"
                                )
                                assert item["title"], (
                                    f"{_rel_url} diagram {item['idx']} missing <svg><title>"
                                )
                                assert item["ariaLabel"], (
                                    f"{_rel_url} diagram {item['idx']} missing svg[aria-label]"
                                )
                                assert item["minTextContrast"] >= 4.5, (
                                    f"{_rel_url} diagram {item['idx']} dark text contrast {item['minTextContrast']:.2f}:1 < 4.5:1"
                                )
                                assert item["minStrokeContrast"] >= 3.0, (
                                    f"{_rel_url} diagram {item['idx']} dark stroke contrast {item['minStrokeContrast']:.2f}:1 < 3.0:1"
                                )

                            # Mobile 375px viewport check: >= 12px effective text & scrollable region semantics
                            diag_page.set_viewport_size({"width": 375, "height": 812})
                            diag_page.evaluate("window.dispatchEvent(new Event('resize'))")
                            diag_page.wait_for_timeout(80)

                            mobile_audit = diag_page.evaluate(
                                """() => {
                                    return Array.from(document.querySelectorAll('.mermaid')).map((container, idx) => {
                                        const svg = container.querySelector('svg');
                                        const vb = svg.viewBox && svg.viewBox.baseVal;
                                        const svgRect = svg.getBoundingClientRect();
                                        const scale = (vb && vb.width > 0) ? (svgRect.width / vb.width) : 1;
                                        let minEffectivePx = Infinity;
                                        svg.querySelectorAll('.nodeLabel, text.actor, .messageText, text.noteText').forEach((el) => {
                                            if (!(el.textContent || '').trim()) return;
                                            const fs = parseFloat(getComputedStyle(el).fontSize) || 16;
                                            minEffectivePx = Math.min(minEffectivePx, fs * scale);
                                        });
                                        const overflowing = container.clientWidth > 0 && container.scrollWidth > container.clientWidth;
                                        return {
                                            idx,
                                            overflowX: getComputedStyle(container).overflowX,
                                            minEffectivePx,
                                            overflowing,
                                            tabindex: container.getAttribute('tabindex'),
                                            role: container.getAttribute('role'),
                                            regionLabel: container.getAttribute('aria-label') || ''
                                        };
                                    });
                                }"""
                            )
                            for m_item in mobile_audit:
                                assert m_item["overflowX"] == "auto"
                                assert m_item["minEffectivePx"] >= 12.0, (
                                    f"{_rel_url} diagram {m_item['idx']} mobile text shrunk to {m_item['minEffectivePx']:.1f}px < 12px"
                                )
                                if m_item["overflowing"]:
                                    page_overflowing += 1
                                    assert m_item["tabindex"] == "0", (
                                        f"{_rel_url} overflowing diagram missing tabindex='0'"
                                    )
                                    assert m_item["role"] == "region", (
                                        f"{_rel_url} overflowing diagram missing role='region'"
                                    )
                                    assert m_item["regionLabel"], (
                                        f"{_rel_url} overflowing diagram missing aria-label"
                                    )
                            return page_diagrams, page_overflowing
                        finally:
                            diag_page.close()

                    page_diag_count, page_overflow_count = _run_with_browser_recovery(
                        _audit_single_diagram_page
                    )
                    rendered_diagram_count += page_diag_count
                    overflowing_mobile_regions += page_overflow_count

                assert rendered_diagram_count == 15, (
                    f"Expected 15 rendered Mermaid diagrams across built HTML, found {rendered_diagram_count}"
                )
                assert overflowing_mobile_regions >= 2, (
                    "Expected wide workflow sequence diagrams to scroll horizontally on 375px viewport"
                )

                # --------------------------------------------------------------
                # 3. Showcase SC 2.5.3 Label in Name & 4 roving tabindex tablists
                # --------------------------------------------------------------
                _reset_context(restart_browser=True)
                contrib_page = context.new_page()
                contrib_page.goto(
                    f"http://127.0.0.1:{port}/reference/contributing.html",
                    wait_until="load",
                )
                contrib_heading_audit = contrib_page.evaluate(
                    """() => {
                        return Array.from(document.querySelectorAll('[role="heading"]')).map((el) => {
                            const cs = getComputedStyle(el);
                            return {
                                text: (el.textContent || '').trim(),
                                ariaLevel: el.getAttribute('aria-level'),
                                inSidebar: !!el.closest('.sidebar-tree'),
                                inToctreeWrapper: !!el.closest('.toctree-wrapper'),
                                borderBottomWidth: parseFloat(cs.borderBottomWidth)
                            };
                        });
                    }"""
                )
                contrib_wrapper = [h for h in contrib_heading_audit if h["inToctreeWrapper"]]
                assert contrib_wrapper == []
                contrib_sidebar = [h for h in contrib_heading_audit if h["inSidebar"]]
                assert len(contrib_sidebar) == 5
                assert any("Maintainer & Contributor" in h["text"] for h in contrib_sidebar)
                for h_item in contrib_heading_audit:
                    assert h_item["ariaLevel"] in {"1", "2", "3", "4", "5", "6"}
                    assert h_item["borderBottomWidth"] == 0.0
                    if h_item["inSidebar"]:
                        assert h_item["ariaLevel"] == "2"
                        assert h_item["borderBottomWidth"] == 0.0
                contrib_page.close()
                _reset_context()

                idx_page = context.new_page()
                idx_page.goto(
                    f"http://127.0.0.1:{port}/index.html",
                    wait_until="load",
                )

                # Verify [role="heading"] aria-level hierarchy & caption styling in Chromium
                assert idx_page.locator("h1").count() == 1
                idx_heading_audit = idx_page.evaluate(
                    """() => {
                        return Array.from(document.querySelectorAll('[role="heading"]')).map((el) => {
                            const cs = getComputedStyle(el);
                            return {
                                text: (el.textContent || '').trim(),
                                tag: el.tagName,
                                ariaLevel: el.getAttribute('aria-level'),
                                inSidebar: !!el.closest('.sidebar-tree'),
                                inToctreeWrapper: !!el.closest('.toctree-wrapper'),
                                isCardRubric: (
                                    el.classList.contains('role-card-title')
                                    || el.classList.contains('diataxis-card-title')
                                ),
                                borderBottomStyle: cs.borderBottomStyle,
                                borderBottomWidth: parseFloat(cs.borderBottomWidth)
                            };
                        });
                    }"""
                )
                assert len(idx_heading_audit) == 12
                idx_wrapper_texts = [h["text"] for h in idx_heading_audit if h["inToctreeWrapper"]]
                assert idx_wrapper_texts == []
                idx_sidebar_texts = [h["text"] for h in idx_heading_audit if h["inSidebar"]]
                assert len(idx_sidebar_texts) == 5
                assert "Maintainer & Contributor:" in idx_sidebar_texts
                idx_card_rubrics = [h for h in idx_heading_audit if h["isCardRubric"]]
                assert len(idx_card_rubrics) == 7
                for h_item in idx_heading_audit:
                    assert h_item["ariaLevel"] in {"1", "2", "3", "4", "5", "6"}, (
                        f"index.html [role='heading'] ({h_item['text']!r}) has invalid aria-level={h_item['ariaLevel']!r}"
                    )
                    if h_item["inSidebar"]:
                        assert h_item["ariaLevel"] == "2"
                    if h_item["isCardRubric"]:
                        assert h_item["tag"] == "P"
                        assert h_item["ariaLevel"] == "3"
                    if h_item["inToctreeWrapper"]:
                        assert h_item["ariaLevel"] == "3"
                        assert h_item["borderBottomWidth"] == 0.0, (
                            f"index.html caption {h_item['text']!r} unexpectedly picked up h2 bottom border"
                        )

                sc_253_checks = idx_page.evaluate(
                    """() => {
                        const cleanVisible = (str) =>
                            str.replace(/^[^A-Za-z0-9]+/, '').replace(/\\s+/g, ' ').trim();
                        const ids = [
                            'ie-dataset-select',
                            'ie-snippet-copy-btn',
                            'cdm-form-select',
                            'cdm-snippet-copy-btn',
                            'cdm-copy-btn',
                            'aud-scenario-select',
                            'aud-snippet-copy-btn',
                            'aud-copy-btn'
                        ];
                        return ids.map((id) => {
                            const el = document.getElementById(id);
                            let visible = '';
                            if (el.tagName === 'SELECT') {
                                const lbl = document.querySelector(`label[for="${id}"]`);
                                visible = lbl ? lbl.textContent : '';
                            } else {
                                visible = el.textContent || '';
                            }
                            const normVisible = cleanVisible(visible);
                            const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                            return {
                                id,
                                normVisible,
                                aria,
                                startsWithVisible: aria.toLowerCase().startsWith(normVisible.toLowerCase())
                            };
                        });
                    }"""
                )
                for chk in sc_253_checks:
                    assert chk["normVisible"], f"Empty visible label for {chk['id']}"
                    assert chk["startsWithVisible"], (
                        f"SC 2.5.3 violation on #{chk['id']}: aria-label={chk['aria']!r} "
                        f"does not start with visible text {chk['normVisible']!r}"
                    )

                # Test all 4 tablists for ArrowRight, ArrowLeft, End, Home + roving tabindex
                tablists_meta = [
                    (None, '[role="tablist"][aria-label="Live Explorer Persona Selection"]'),
                    ("#tab-integration", '[role="tablist"][aria-label="Output View"]'),
                    ("#tab-datamanager", '[role="tablist"][aria-label="Form Schema View"]'),
                    ("#tab-auditor", '[role="tablist"][aria-label="Auditor View"]'),
                ]
                for parent_persona_btn, tablist_sel in tablists_meta:
                    if parent_persona_btn:
                        idx_page.locator(parent_persona_btn).click()

                    tabs = idx_page.locator(f"{tablist_sel} [role='tab']")
                    count = tabs.count()
                    assert count >= 2

                    # Initial state: first tab selected with tabindex="0", others "-1"
                    tabs.nth(0).click()
                    tabs.nth(0).focus()
                    for i in range(count):
                        expected_ti = "0" if i == 0 else "-1"
                        assert tabs.nth(i).get_attribute("tabindex") == expected_ti

                    # ArrowRight -> index 1
                    idx_page.keyboard.press("ArrowRight")
                    assert tabs.nth(1).get_attribute("aria-selected") == "true"
                    assert tabs.nth(1).get_attribute("tabindex") == "0"
                    assert tabs.nth(0).get_attribute("tabindex") == "-1"
                    focused_id = idx_page.evaluate(
                        "document.activeElement && document.activeElement.id"
                    )
                    assert focused_id == tabs.nth(1).get_attribute("id")

                    # End -> last index
                    idx_page.keyboard.press("End")
                    assert tabs.nth(count - 1).get_attribute("aria-selected") == "true"
                    assert tabs.nth(count - 1).get_attribute("tabindex") == "0"
                    focused_id = idx_page.evaluate(
                        "document.activeElement && document.activeElement.id"
                    )
                    assert focused_id == tabs.nth(count - 1).get_attribute("id")

                    # Home -> index 0
                    idx_page.keyboard.press("Home")
                    assert tabs.nth(0).get_attribute("aria-selected") == "true"
                    assert tabs.nth(0).get_attribute("tabindex") == "0"
                    focused_id = idx_page.evaluate(
                        "document.activeElement && document.activeElement.id"
                    )
                    assert focused_id == tabs.nth(0).get_attribute("id")

                    # ArrowLeft from index 0 wraps to count - 1
                    idx_page.keyboard.press("ArrowLeft")
                    assert tabs.nth(count - 1).get_attribute("aria-selected") == "true"
                    assert tabs.nth(count - 1).get_attribute("tabindex") == "0"
                    focused_id = idx_page.evaluate(
                        "document.activeElement && document.activeElement.id"
                    )
                    assert focused_id == tabs.nth(count - 1).get_attribute("id")

                # --------------------------------------------------------------
                # 4. Showcase index.html: forced-colors, prefers-contrast: more,
                #    focus-visible, 375px mobile layout, clipboard & hashchange
                # --------------------------------------------------------------
                idx_page_errors: list[str] = []
                idx_page.on("pageerror", lambda exc: idx_page_errors.append(str(exc)))
                idx_page.add_script_tag(content=contrast_helper_js)
                idx_page.evaluate(
                    """() => {
                        window.__unhandledRejections = [];
                        window.addEventListener('unhandledrejection', (ev) => {
                            ev.preventDefault();
                            window.__unhandledRejections.push(
                                String(ev.reason && (ev.reason.message || ev.reason))
                            );
                        });
                    }"""
                )

                # Reset to Integration Engineer / Tabular View at desktop viewport
                idx_page.set_viewport_size({"width": 1280, "height": 900})
                idx_page.locator("#tab-integration").click()
                idx_page.locator("#ie-tab-table").click()

                # 4a. Default mode :focus-visible on .explorer-copy-btn and .quick-start-callout a
                idx_page.locator("#ie-tab-json").click()
                idx_page.locator("#ie-copy-btn").focus()
                idx_page.keyboard.press("Shift")
                copy_focus_default = idx_page.evaluate(
                    """() => {
                        const btn = document.getElementById('ie-copy-btn');
                        const cs = getComputedStyle(btn);
                        return {
                            matches: btn.matches(':focus-visible'),
                            style: cs.outlineStyle,
                            width: cs.outlineWidth
                        };
                    }"""
                )
                assert copy_focus_default == {
                    "matches": True,
                    "style": "solid",
                    "width": "2px",
                }

                callout_link = idx_page.locator("#panel-integration .quick-start-callout a")
                callout_link.focus()
                idx_page.keyboard.press("Shift")
                callout_focus_default = idx_page.evaluate(
                    """() => {
                        const link = document.querySelector('#panel-integration .quick-start-callout a');
                        const cs = getComputedStyle(link);
                        return {
                            matches: link.matches(':focus-visible'),
                            style: cs.outlineStyle,
                            width: cs.outlineWidth
                        };
                    }"""
                )
                assert callout_focus_default == {
                    "matches": True,
                    "style": "solid",
                    "width": "2px",
                }

                # 4b. @media (forced-colors: active) on index.html
                idx_page.emulate_media(forced_colors="active")
                idx_page.locator("#tab-integration").click()
                idx_page.locator("#ie-tab-table").click()
                fc_ie_audit = idx_page.evaluate(
                    """() => {
                        const probe = document.createElement('span');
                        probe.style.cssText =
                            'forced-color-adjust: none !important; background-color: Highlight !important; color: HighlightText !important; border: 1px solid CanvasText !important; display: none;';
                        document.body.appendChild(probe);
                        const probeCs = getComputedStyle(probe);
                        const sysHighlight = probeCs.backgroundColor;
                        const sysHighlightText = probeCs.color;
                        const sysCanvasText = probeCs.borderTopColor;
                        probe.remove();

                        const borderInfo = (el) => {
                            const cs = getComputedStyle(el);
                            const styles = [
                                cs.borderTopStyle,
                                cs.borderRightStyle,
                                cs.borderBottomStyle,
                                cs.borderLeftStyle
                            ];
                            const widths = [
                                parseFloat(cs.borderTopWidth),
                                parseFloat(cs.borderRightWidth),
                                parseFloat(cs.borderBottomWidth),
                                parseFloat(cs.borderLeftWidth)
                            ];
                            return {
                                bg: cs.backgroundColor,
                                color: cs.color,
                                borderColor: cs.borderTopColor,
                                allSolid: styles.every((s) => s === 'solid'),
                                minWidth: Math.min(...widths)
                            };
                        };

                        return {
                            sysHighlight,
                            sysHighlightText,
                            sysCanvasText,
                            activePersonaTab: borderInfo(document.getElementById('tab-integration')),
                            inactivePersonaTab: borderInfo(document.getElementById('tab-datamanager')),
                            activeOutputTab: borderInfo(document.getElementById('ie-tab-table')),
                            inactiveOutputTab: borderInfo(document.getElementById('ie-tab-json')),
                            clientBadge: borderInfo(document.querySelector('.showcase-client-badge')),
                            statusBadge: borderInfo(document.querySelector('#ie-view-table .status-badge'))
                        };
                    }"""
                )
                for active_key in ("activePersonaTab", "activeOutputTab"):
                    act = fc_ie_audit[active_key]
                    assert act["bg"] == fc_ie_audit["sysHighlight"], (
                        f"forced-colors {active_key} bg {act['bg']} != Highlight {fc_ie_audit['sysHighlight']}"
                    )
                    assert act["color"] == fc_ie_audit["sysHighlightText"], (
                        f"forced-colors {active_key} color {act['color']} != HighlightText {fc_ie_audit['sysHighlightText']}"
                    )
                    assert act["allSolid"] is True
                    assert act["minWidth"] >= 1.0

                assert (
                    fc_ie_audit["activePersonaTab"]["bg"] != fc_ie_audit["inactivePersonaTab"]["bg"]
                )
                assert (
                    fc_ie_audit["activeOutputTab"]["bg"] != fc_ie_audit["inactiveOutputTab"]["bg"]
                )
                for bordered_key in (
                    "inactivePersonaTab",
                    "inactiveOutputTab",
                    "clientBadge",
                    "statusBadge",
                ):
                    info = fc_ie_audit[bordered_key]
                    assert info["allSolid"] is True, (
                        f"forced-colors {bordered_key} missing solid border"
                    )
                    assert info["minWidth"] >= 1.0, (
                        f"forced-colors {bordered_key} border width {info['minWidth']} < 1px"
                    )
                for canvas_badge_key in ("clientBadge", "statusBadge"):
                    assert (
                        fc_ie_audit[canvas_badge_key]["borderColor"] == fc_ie_audit["sysCanvasText"]
                    )

                idx_page.locator("#tab-datamanager").click()
                idx_page.locator("#cdm-tab-crf").click()
                fc_cdm_badges = idx_page.evaluate(
                    """() => {
                        const probe = document.createElement('span');
                        probe.style.cssText =
                            'forced-color-adjust: none !important; border: 1px solid CanvasText !important; display: none;';
                        document.body.appendChild(probe);
                        const sysCanvasText = getComputedStyle(probe).borderTopColor;
                        probe.remove();

                        const check = (sel) => {
                            const el = document.querySelector(sel);
                            const cs = getComputedStyle(el);
                            return {
                                allSolid: [
                                    cs.borderTopStyle,
                                    cs.borderRightStyle,
                                    cs.borderBottomStyle,
                                    cs.borderLeftStyle
                                ].every((s) => s === 'solid'),
                                minWidth: Math.min(
                                    parseFloat(cs.borderTopWidth),
                                    parseFloat(cs.borderRightWidth),
                                    parseFloat(cs.borderBottomWidth),
                                    parseFloat(cs.borderLeftWidth)
                                ),
                                borderColor: cs.borderTopColor
                            };
                        };
                        return {
                            sysCanvasText,
                            crfTag: check('#cdm-view-crf .crf-tag'),
                            crfRequired: check('#cdm-view-crf .crf-badge-required'),
                            crfOptional: check('#cdm-view-crf .crf-badge-optional')
                        };
                    }"""
                )
                for crf_key in ("crfTag", "crfRequired", "crfOptional"):
                    c_info = fc_cdm_badges[crf_key]
                    assert c_info["allSolid"] is True
                    assert c_info["minWidth"] >= 1.0
                    assert c_info["borderColor"] == fc_cdm_badges["sysCanvasText"]

                idx_page.locator("#cdm-tab-json").click()
                idx_page.locator("#cdm-copy-btn").focus()
                idx_page.keyboard.press("Shift")
                fc_copy_focus = idx_page.evaluate(
                    """() => {
                        const btn = document.getElementById('cdm-copy-btn');
                        const cs = getComputedStyle(btn);
                        return {
                            allSolid: [
                                cs.borderTopStyle,
                                cs.borderRightStyle,
                                cs.borderBottomStyle,
                                cs.borderLeftStyle
                            ].every((s) => s === 'solid'),
                            minWidth: Math.min(
                                parseFloat(cs.borderTopWidth),
                                parseFloat(cs.borderRightWidth),
                                parseFloat(cs.borderBottomWidth),
                                parseFloat(cs.borderLeftWidth)
                            ),
                            matchesFocus: btn.matches(':focus-visible'),
                            outlineStyle: cs.outlineStyle,
                            outlineWidth: cs.outlineWidth
                        };
                    }"""
                )
                assert fc_copy_focus["allSolid"] is True
                assert fc_copy_focus["minWidth"] >= 1.0
                assert fc_copy_focus["matchesFocus"] is True
                assert fc_copy_focus["outlineStyle"] == "solid"
                assert fc_copy_focus["outlineWidth"] == "2px"

                idx_page.locator("#panel-datamanager .quick-start-callout a").first.focus()
                idx_page.keyboard.press("Shift")
                fc_callout_focus = idx_page.evaluate(
                    """() => {
                        const link = document.querySelector('#panel-datamanager .quick-start-callout a');
                        const cs = getComputedStyle(link);
                        return {
                            matches: link.matches(':focus-visible'),
                            style: cs.outlineStyle,
                            width: cs.outlineWidth
                        };
                    }"""
                )
                assert fc_callout_focus == {
                    "matches": True,
                    "style": "solid",
                    "width": "2px",
                }
                fc_selects = idx_page.evaluate(
                    """() => ['#ie-dataset-select', '#cdm-form-select', '#aud-scenario-select'].map((sel) => {
                        const el = document.querySelector(sel);
                        const cs = getComputedStyle(el);
                        return {
                            sel,
                            appearance: cs.appearance,
                            bgImage: cs.backgroundImage,
                            borderSolid: cs.borderTopStyle === 'solid' && parseFloat(cs.borderTopWidth) >= 1
                        };
                    })"""
                )
                for sel_info in fc_selects:
                    assert sel_info["appearance"] != "none", (
                        f"forced-colors {sel_info['sel']} appearance stayed 'none' (hides native chevron)"
                    )
                    assert sel_info["bgImage"] == "none", (
                        f"forced-colors {sel_info['sel']} retained custom background-image"
                    )
                    assert sel_info["borderSolid"] is True
                idx_page.emulate_media(forced_colors="none")

                # 4b-2. .explorer-select SVG chevron contrast >= 4.5:1 in dark & auto-dark modes
                for scheme, theme_attr in (("light", "light"), ("dark", "dark"), ("dark", "auto")):
                    idx_page.emulate_media(color_scheme=scheme, contrast="no-preference")
                    idx_page.evaluate(f"document.body.setAttribute('data-theme', '{theme_attr}')")
                    chevron_audit = idx_page.evaluate(
                        """async () => {
                            const h = window.__wcagHelpers;
                            const el = document.getElementById('ie-dataset-select');
                            const cs = getComputedStyle(el);
                            const bg = h.effectiveBg(el);
                            const m = cs.backgroundImage.match(/^url\\("?(data:image\\/svg\\+xml[^")]+)"?\\)$/);
                            if (!m) return { ok: false, reason: cs.backgroundImage };
                            const commaIdx = m[1].indexOf(',');
                            const decoded = decodeURIComponent(m[1].slice(commaIdx + 1));
                            const strokeMatch = decoded.match(/stroke=['"](#[0-9a-fA-F]{6})['"]/);
                            if (!strokeMatch) return { ok: false, reason: decoded };
                            const hex = strokeMatch[1];
                            const fg = {
                                r: parseInt(hex.slice(1, 3), 16),
                                g: parseInt(hex.slice(3, 5), 16),
                                b: parseInt(hex.slice(5, 7), 16),
                                a: 1
                            };
                            // Also rasterize onto a canvas to verify rendered non-transparent chevron pixels
                            const img = new Image();
                            img.src = m[1];
                            await new Promise((res, rej) => { img.onload = res; img.onerror = rej; });
                            const canvas = document.createElement('canvas');
                            canvas.width = 24;
                            canvas.height = 24;
                            const ctx = canvas.getContext('2d');
                            ctx.fillStyle = `rgb(${Math.round(bg.r)}, ${Math.round(bg.g)}, ${Math.round(bg.b)})`;
                            ctx.fillRect(0, 0, 24, 24);
                            ctx.drawImage(img, 0, 0, 24, 24);
                            const data = ctx.getImageData(0, 0, 24, 24).data;
                            let maxPixelContrast = 1;
                            for (let i = 0; i < data.length; i += 4) {
                                const px = { r: data[i], g: data[i + 1], b: data[i + 2], a: 1 };
                                maxPixelContrast = Math.max(maxPixelContrast, h.ratio(px, bg));
                            }
                            return {
                                ok: true,
                                strokeRatio: h.ratio(fg, bg),
                                maxPixelContrast
                            };
                        }"""
                    )
                    assert chevron_audit["ok"] is True, f"Invalid select SVG: {chevron_audit}"
                    assert chevron_audit["strokeRatio"] >= 4.5, (
                        f"Select chevron stroke contrast {chevron_audit['strokeRatio']:.2f}:1 < 4.5:1 "
                        f"for scheme={scheme}, data-theme={theme_attr}"
                    )
                    assert chevron_audit["maxPixelContrast"] >= 4.5
                idx_page.emulate_media(color_scheme="light", contrast="no-preference")

                # 4b-3. Interactive control border-vs-parent contrast >= 3.0:1 (WCAG 2.2 SC 1.4.11)
                idx_page.locator("#tab-integration").click()
                idx_page.locator("#ie-tab-json").click()
                idx_page.evaluate(
                    "() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }"
                )
                for theme in ("light", "dark"):
                    idx_page.emulate_media(color_scheme=theme, contrast="no-preference")
                    idx_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                    idx_border_ratios = idx_page.evaluate(
                        """() => {
                            const h = window.__wcagHelpers;
                            return {
                                sidebarSearch: h.borderContrast(document.querySelector('.sidebar-search')),
                                explorerSelect: h.borderContrast(document.querySelector('#panel-integration .explorer-select')),
                                modeSegmentedToggle: h.borderContrast(document.querySelector('#panel-integration .mode-segmented-toggle')),
                                explorerOutputTabs: h.borderContrast(document.querySelector('#panel-integration .explorer-output-tabs')),
                                explorerSnippetCopyBtn: h.borderContrast(document.querySelector('#panel-integration .explorer-snippet-copy-btn')),
                                explorerCopyBtn: h.borderContrast(document.querySelector('#panel-integration .explorer-copy-btn'))
                            };
                        }"""
                    )
                    for ctrl_name, b_ratio in idx_border_ratios.items():
                        assert b_ratio >= 3.0, (
                            f"index.html {theme} mode {ctrl_name} border-vs-parent contrast "
                            f"{b_ratio:.2f}:1 < 3.0:1 (WCAG 2.2 SC 1.4.11)"
                        )
                idx_page.emulate_media(color_scheme="light", contrast="no-preference")
                idx_page.evaluate("document.body.setAttribute('data-theme', 'light')")

                # 4c. @media (prefers-contrast: more) >= 7.0:1 across auto, light, and dark modes on index.html
                for color_scheme, theme in (
                    ("light", "auto"),
                    ("dark", "auto"),
                    ("light", "light"),
                    ("dark", "dark"),
                ):
                    idx_page.emulate_media(contrast="more", color_scheme=color_scheme)
                    idx_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                    idx_page.locator("#tab-integration").click()
                    idx_page.locator("#ie-tab-table").click()
                    idx_page.locator("#ie-dataset-select").select_option("records")
                    ie_records_hc = idx_page.evaluate(
                        """() => {
                            const h = window.__wcagHelpers;
                            const badges = Array.from(document.querySelectorAll('#ie-view-table .status-badge'));
                            return {
                                clientBadge: h.elementContrast(document.querySelector('.showcase-client-badge')),
                                ieMetricBadge: h.elementContrast(document.getElementById('ie-metric-badge')),
                                minStatusSuccess: Math.min(...badges.map((b) => h.elementContrast(b)))
                            };
                        }"""
                    )
                    idx_page.locator("#ie-dataset-select").select_option("queries")
                    ie_queries_hc = idx_page.evaluate(
                        """() => {
                            const h = window.__wcagHelpers;
                            const badges = Array.from(document.querySelectorAll('#ie-view-table .status-badge'));
                            return {
                                minStatusQueries: Math.min(...badges.map((b) => h.elementContrast(b)))
                            };
                        }"""
                    )
                    idx_page.locator("#ie-dataset-select").select_option("records")

                    idx_page.locator("#tab-datamanager").click()
                    idx_page.locator("#cdm-tab-crf").click()
                    cdm_hc = idx_page.evaluate(
                        """() => {
                            const h = window.__wcagHelpers;
                            const hlSpans = Array.from(document.querySelectorAll('div.highlight span[class]'))
                                .filter((sp) => sp.getClientRects().length > 0 && (sp.textContent || '').trim());
                            return {
                                cdmMetricBadge: h.elementContrast(document.getElementById('cdm-metric-badge')),
                                crfTag: h.elementContrast(document.querySelector('#cdm-view-crf .crf-tag')),
                                crfRequired: h.elementContrast(document.querySelector('#cdm-view-crf .crf-badge-required')),
                                crfOptional: h.elementContrast(document.querySelector('#cdm-view-crf .crf-badge-optional')),
                                activeTab: h.elementContrast(document.getElementById('tab-datamanager')),
                                inactiveTab: h.elementContrast(document.getElementById('tab-integration')),
                                modeSdkBtn: h.elementContrast(document.getElementById('cdm-mode-sdk')),
                                selectCtrl: h.elementContrast(document.getElementById('cdm-form-select')),
                                minHighlightSpan: hlSpans.length ? Math.min(...hlSpans.map((sp) => h.elementContrast(sp))) : 7.5
                            };
                        }"""
                    )
                    combined_hc = {**ie_records_hc, **ie_queries_hc, **cdm_hc}
                    for badge_name, ratio_val in combined_hc.items():
                        assert ratio_val >= 7.0, (
                            f"index.html prefers-contrast: more (scheme={color_scheme}, theme={theme}) "
                            f"{badge_name} contrast {ratio_val:.2f}:1 < 7.0:1"
                        )

                    idx_page.locator(".hero-copy-btn").focus()
                    idx_page.keyboard.press("Shift")
                    hero_hc = idx_page.evaluate(
                        """() => {
                            const btn = document.querySelector('.hero-copy-btn');
                            const cs = getComputedStyle(btn);
                            return {
                                borderTopWidth: cs.borderTopWidth,
                                borderRightWidth: cs.borderRightWidth,
                                borderBottomWidth: cs.borderBottomWidth,
                                borderLeftWidth: cs.borderLeftWidth,
                                focusVisible: btn.matches(':focus-visible'),
                                outlineWidth: cs.outlineWidth,
                                outlineStyle: cs.outlineStyle
                            };
                        }"""
                    )
                    assert hero_hc["borderTopWidth"] == "2px", (
                        f"Expected 2px borderTopWidth on .hero-copy-btn under prefers-contrast: more "
                        f"(scheme={color_scheme}, theme={theme}), got {hero_hc}"
                    )
                    assert hero_hc["borderRightWidth"] == "2px"
                    assert hero_hc["borderBottomWidth"] == "2px"
                    assert hero_hc["borderLeftWidth"] == "2px"
                    assert hero_hc["focusVisible"] is True
                    assert hero_hc["outlineWidth"] == "2px"
                    assert hero_hc["outlineStyle"] == "solid"

                idx_page.emulate_media(contrast="no-preference", color_scheme="light")
                idx_page.evaluate("document.body.setAttribute('data-theme', 'light')")

                # 4c-2. Role card order parity, reduced-motion instant launch + focus into showcase,
                #       REST envelope + 4 queries + nested recordData, live button announcements, and VPAT tabs
                role_order_audit = idx_page.evaluate(
                    """() => ({
                        cards: Array.from(document.querySelectorAll('.role-card-launch-btn')).map(
                            (b) => b.getAttribute('data-persona-target')
                        ),
                        tabs: Array.from(document.querySelectorAll('.showcase-persona-tab')).map(
                            (t) => t.getAttribute('data-target')
                        )
                    })"""
                )
                assert role_order_audit["cards"] == [
                    "panel-integration",
                    "panel-datamanager",
                    "panel-auditor",
                ]
                assert role_order_audit["cards"] == role_order_audit["tabs"]

                idx_page.emulate_media(reduced_motion="reduce")
                rm_transitions = idx_page.evaluate(
                    """() => ({
                        roleCard: getComputedStyle(document.querySelector('.role-card')).transitionDuration,
                        personaTab: getComputedStyle(document.getElementById('tab-integration')).transitionDuration,
                        modePillBtn: getComputedStyle(document.getElementById('cdm-mode-sdk')).transitionDuration,
                        copyBtn: getComputedStyle(document.getElementById('ie-copy-btn')).transitionDuration,
                        heroCopyBtn: getComputedStyle(document.querySelector('.hero-copy-btn')).transitionDuration,
                        diataxisCards: Array.from(document.querySelectorAll('.diataxis-card')).map(
                            (card) => getComputedStyle(card).transitionDuration
                        )
                    })"""
                )
                assert rm_transitions["roleCard"] == "0s"
                assert rm_transitions["personaTab"] == "0s"
                assert rm_transitions["modePillBtn"] == "0s"
                assert rm_transitions["copyBtn"] == "0s"
                assert rm_transitions["heroCopyBtn"] == "0s"
                assert rm_transitions["diataxisCards"] == ["0s", "0s", "0s", "0s"]
                idx_page.evaluate("globalThis.scrollTo({ top: 0, behavior: 'auto' })")
                cdm_launch_btn = idx_page.locator(
                    '.role-card-launch-btn[data-persona-target="panel-datamanager"]'
                )
                cdm_launch_btn.focus()
                idx_page.keyboard.press("Enter")
                after_enter = idx_page.evaluate(
                    """() => ({
                        activeId: document.activeElement && document.activeElement.id,
                        inShowcase: !!(
                            document.activeElement &&
                            document.activeElement.closest('#interactive-showcase-root')
                        ),
                        scrollY: window.scrollY
                    })"""
                )
                assert after_enter["activeId"] == "tab-datamanager"
                assert after_enter["inShowcase"] is True
                assert after_enter["scrollY"] > 0
                idx_page.keyboard.press("Tab")
                after_tab = idx_page.evaluate(
                    """() => ({
                        activeId: document.activeElement && document.activeElement.id,
                        inShowcase: !!(
                            document.activeElement &&
                            document.activeElement.closest('#interactive-showcase-root')
                        ),
                        inRoleCard: !!(
                            document.activeElement &&
                            document.activeElement.closest('.role-card')
                        )
                    })"""
                )
                assert after_tab["inShowcase"] is True
                assert after_tab["inRoleCard"] is False
                idx_page.emulate_media(reduced_motion="no-preference")

                # REST mode envelope, nested recordData, and 4 Queries verification
                idx_page.locator("#tab-integration").click()
                idx_page.locator("#ie-dataset-select").select_option("records")
                idx_page.locator("#ie-mode-rest").click()
                rest_records_payload = json.loads(
                    idx_page.evaluate("document.querySelector('#ie-json-pre code').textContent")
                )
                assert set(rest_records_payload.keys()) == {"metadata", "pagination", "data"}
                assert rest_records_payload["pagination"]["size"] == 10
                assert rest_records_payload["pagination"]["totalElements"] == 4
                assert isinstance(rest_records_payload["data"][0]["recordData"], dict)

                idx_page.locator("#ie-dataset-select").select_option("queries")
                rest_queries_payload = json.loads(
                    idx_page.evaluate("document.querySelector('#ie-json-pre code').textContent")
                )
                assert set(rest_queries_payload.keys()) == {"metadata", "pagination", "data"}
                assert rest_queries_payload["pagination"]["size"] == 25
                assert len(rest_queries_payload["data"]) == 4
                assert rest_queries_payload["data"][0]["annotationId"] == 701
                assert rest_queries_payload["data"][0]["recordId"] == 601
                idx_page.locator("#ie-mode-sdk").click()
                idx_page.locator("#ie-dataset-select").select_option("records")

                # Read-only SDK/CLI snippet toggles & VPAT sub-tab labels
                idx_page.locator("#tab-datamanager").click()
                cdm_sdk_snippet = idx_page.evaluate(
                    "document.getElementById('cdm-code-display').textContent"
                )
                idx_page.locator("#cdm-mode-cli").click()
                cdm_cli_snippet = idx_page.evaluate(
                    "document.getElementById('cdm-code-display').textContent"
                )
                assert "load_from_api" in cdm_sdk_snippet
                assert "imednet datadict from-api STUDY --simulation" in cdm_cli_snippet
                idx_page.locator("#cdm-mode-sdk").click()

                idx_page.locator("#tab-auditor").click()
                aud_sdk_snippet = idx_page.evaluate(
                    "document.getElementById('aud-code-display').textContent"
                )
                idx_page.locator("#aud-mode-cli").click()
                aud_cli_snippet = idx_page.evaluate(
                    "document.getElementById('aud-code-display').textContent"
                )
                assert "RecordRevision.validate_chain" in aud_sdk_snippet
                assert "imednet record-revisions list STUDY --simulation" in aud_cli_snippet
                idx_page.locator("#aud-mode-sdk").click()
                idx_page.locator("#aud-scenario-select").select_option("vpat")
                vpat_tabs = idx_page.evaluate(
                    """() => ({
                        table: document.getElementById('aud-tab-table').textContent,
                        json: document.getElementById('aud-tab-json').textContent
                    })"""
                )
                assert vpat_tabs == {
                    "table": "VPAT Conformance Criteria",
                    "json": "VPAT Conformance JSON",
                }
                idx_page.locator("#aud-scenario-select").select_option("part11")
                part11_tabs = idx_page.evaluate(
                    """() => ({
                        table: document.getElementById('aud-tab-table').textContent,
                        json: document.getElementById('aud-tab-json').textContent
                    })"""
                )
                assert part11_tabs == {
                    "table": "Audit Trail Records",
                    "json": "Signed Audit JSON",
                }

                # 4d. Mobile 375x812 viewport: wrapped tabs, non-overlapping JSON copy buttons, >= 44px targets
                idx_page.set_viewport_size({"width": 375, "height": 812})
                idx_page.evaluate("window.dispatchEvent(new Event('resize'))")
                idx_page.wait_for_timeout(60)

                mobile_tabs_audit = idx_page.evaluate(
                    """() => {
                        const container = document.querySelector('.showcase-persona-tabs');
                        const cRect = container.getBoundingClientRect();
                        const cStyle = getComputedStyle(container);
                        const tabs = ['tab-integration', 'tab-datamanager', 'tab-auditor'].map((id) => {
                            const el = document.getElementById(id);
                            const r = el.getBoundingClientRect();
                            const cs = getComputedStyle(el);
                            return {
                                id,
                                left: r.left,
                                right: r.right,
                                height: r.height,
                                whiteSpace: cs.whiteSpace,
                                fitsHorizontally: r.left >= cRect.left - 0.5 && r.right <= cRect.right + 0.5
                            };
                        });
                        return {
                            flexWrap: cStyle.flexWrap,
                            overflowing: container.scrollWidth > container.clientWidth + 1,
                            tabs
                        };
                    }"""
                )
                assert mobile_tabs_audit["flexWrap"] == "wrap"
                assert mobile_tabs_audit["overflowing"] is False, (
                    "Persona tabs container horizontally overflows at 375px"
                )
                for t_info in mobile_tabs_audit["tabs"]:
                    assert t_info["whiteSpace"] == "normal"
                    assert t_info["fitsHorizontally"] is True, (
                        f"#{t_info['id']} horizontally clipped at 375px: {t_info}"
                    )
                    assert t_info["height"] >= 44.0, (
                        f"#{t_info['id']} mobile height {t_info['height']:.1f}px < 44px"
                    )

                panel_json_specs = [
                    (
                        "#tab-integration",
                        "#ie-tab-table",
                        "#ie-tab-json",
                        "ie-view-json",
                        "ie-copy-btn",
                        "ie-json-pre",
                        "#ie-dataset-select",
                        True,
                    ),
                    (
                        "#tab-datamanager",
                        "#cdm-tab-crf",
                        "#cdm-tab-json",
                        "cdm-view-json",
                        "cdm-copy-btn",
                        "cdm-json-pre",
                        "#cdm-form-select",
                        False,
                    ),
                    (
                        "#tab-auditor",
                        "#aud-tab-table",
                        "#aud-tab-json",
                        "aud-view-json",
                        "aud-copy-btn",
                        "aud-json-pre",
                        "#aud-scenario-select",
                        False,
                    ),
                ]
                for (
                    persona_sel,
                    primary_subtab_sel,
                    json_subtab_sel,
                    wrapper_id,
                    copy_id,
                    pre_id,
                    select_sel,
                    has_mode_pills,
                ) in panel_json_specs:
                    idx_page.locator(persona_sel).click()
                    idx_page.locator(primary_subtab_sel).click()
                    # Hidden JSON wrapper must stay display: none
                    hidden_display = idx_page.evaluate(
                        f"getComputedStyle(document.getElementById('{wrapper_id}')).display"
                    )
                    assert hidden_display == "none", (
                        f"Hidden #{wrapper_id} must remain display: none, got {hidden_display!r}"
                    )

                    idx_page.locator(json_subtab_sel).click()
                    mobile_panel_audit = idx_page.evaluate(
                        f"""() => {{
                            const intersects = (a, b) => !(
                                a.right <= b.left ||
                                a.left >= b.right ||
                                a.bottom <= b.top ||
                                a.top >= b.bottom
                            );
                            const wrapper = document.getElementById('{wrapper_id}');
                            const copyBtn = document.getElementById('{copy_id}');
                            const pre = document.getElementById('{pre_id}');
                            const selectEl = document.querySelector('{select_sel}');
                            const outTabs = Array.from(wrapper.parentElement.querySelectorAll('.explorer-output-tab'));
                            const modePills = {str(has_mode_pills).lower()}
                                ? Array.from(wrapper.parentElement.querySelectorAll('.mode-pill-btn'))
                                : [];

                            const btnBefore = copyBtn.getBoundingClientRect();
                            const preBefore = pre.getBoundingClientRect();
                            const overlapBefore = intersects(btnBefore, preBefore);

                            pre.scrollTop = pre.scrollHeight;
                            pre.scrollLeft = pre.scrollWidth;
                            const btnAfter = copyBtn.getBoundingClientRect();
                            const preAfter = pre.getBoundingClientRect();
                            const overlapAfter = intersects(btnAfter, preAfter);

                            return {{
                                wrapperDisplay: getComputedStyle(wrapper).display,
                                wrapperFlexDir: getComputedStyle(wrapper).flexDirection,
                                overlapBefore,
                                overlapAfter,
                                btnAbovePre: btnAfter.bottom <= preAfter.top + 0.5,
                                copyHeight: btnBefore.height,
                                selectHeight: selectEl.getBoundingClientRect().height,
                                minOutputTabHeight: Math.min(...outTabs.map((t) => t.getBoundingClientRect().height)),
                                minModePillHeight: modePills.length
                                    ? Math.min(...modePills.map((p) => p.getBoundingClientRect().height))
                                    : 44.0
                            }};
                        }}"""
                    )
                    assert mobile_panel_audit["wrapperDisplay"] == "flex"
                    assert mobile_panel_audit["wrapperFlexDir"] == "column"
                    assert mobile_panel_audit["overlapBefore"] is False, (
                        f"#{copy_id} overlaps #{pre_id} before scrolling at 375px"
                    )
                    assert mobile_panel_audit["overlapAfter"] is False, (
                        f"#{copy_id} overlaps #{pre_id} after scrolling at 375px"
                    )
                    assert mobile_panel_audit["btnAbovePre"] is True
                    assert mobile_panel_audit["copyHeight"] >= 44.0
                    assert mobile_panel_audit["selectHeight"] >= 44.0
                    assert mobile_panel_audit["minOutputTabHeight"] >= 44.0
                    assert mobile_panel_audit["minModePillHeight"] >= 44.0

                # 4e. Copy button dimension stability, clipboard failure/missing announcements, and hashchange preservation
                idx_page.set_viewport_size({"width": 1280, "height": 900})
                idx_page.locator("#tab-integration").click()
                idx_page.locator("#ie-tab-json").click()

                # Mock resolved clipboard to verify stable button dimensions and 1500ms reset
                idx_page.evaluate(
                    """() => {
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: { writeText: () => Promise.resolve() }
                        });
                    }"""
                )
                dims_before = idx_page.evaluate(
                    """() => {
                        const r = document.getElementById('ie-copy-btn').getBoundingClientRect();
                        return { width: r.width, height: r.height };
                    }"""
                )
                idx_page.locator("#ie-copy-btn").click()
                idx_page.wait_for_function(
                    "() => document.getElementById('ie-copy-btn').textContent === 'Copied!'"
                )
                dims_copied = idx_page.evaluate(
                    """() => {
                        const r = document.getElementById('ie-copy-btn').getBoundingClientRect();
                        return {
                            width: r.width,
                            height: r.height,
                            badge: document.getElementById('ie-metric-badge').textContent
                        };
                    }"""
                )
                assert abs(dims_copied["width"] - dims_before["width"]) < 0.5
                assert abs(dims_copied["height"] - dims_before["height"]) < 0.5
                assert "Copied to clipboard" in dims_copied["badge"]

                idx_page.wait_for_function(
                    "() => document.getElementById('ie-copy-btn').textContent === 'Copy JSON'",
                    timeout=3000,
                )

                # Mock rejected clipboard (NotAllowedError) across all 3 panels
                idx_page.evaluate(
                    """() => {
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: {
                                writeText: () => Promise.reject(
                                    new DOMException('Write permission denied.', 'NotAllowedError')
                                )
                            }
                        });
                    }"""
                )
                for persona_sel, json_subtab_sel, copy_id, badge_id in [
                    ("#tab-integration", "#ie-tab-json", "ie-copy-btn", "ie-metric-badge"),
                    ("#tab-datamanager", "#cdm-tab-json", "cdm-copy-btn", "cdm-metric-badge"),
                    ("#tab-auditor", "#aud-tab-json", "aud-copy-btn", "aud-metric-badge"),
                ]:
                    idx_page.locator(persona_sel).click()
                    idx_page.locator(json_subtab_sel).click()
                    pre_click_rect = idx_page.evaluate(
                        f"""() => {{
                            const r = document.getElementById('{copy_id}').getBoundingClientRect();
                            return {{ width: r.width, height: r.height }};
                        }}"""
                    )
                    idx_page.locator(f"#{copy_id}").click()
                    idx_page.wait_for_function(
                        f"() => document.getElementById('{copy_id}').textContent === 'Copy failed'"
                    )
                    fail_state = idx_page.evaluate(
                        f"""() => {{
                            const h = window.__wcagHelpers;
                            const r = document.getElementById('{copy_id}').getBoundingClientRect();
                            const badgeEl = document.getElementById('{badge_id}');
                            return {{
                                width: r.width,
                                height: r.height,
                                badge: badgeEl.textContent,
                                hasDangerClass: badgeEl.classList.contains('explorer-metric-badge--danger'),
                                dangerContrast: h.elementContrast(badgeEl)
                            }};
                        }}"""
                    )
                    assert abs(fail_state["width"] - pre_click_rect["width"]) < 0.5
                    assert abs(fail_state["height"] - pre_click_rect["height"]) < 0.5
                    assert "Copy JSON failed" in fail_state["badge"]
                    assert "Clipboard unavailable" in fail_state["badge"]
                    assert fail_state["hasDangerClass"] is True
                    assert fail_state["dangerContrast"] >= 4.5

                # Verify prefers-contrast: more danger badge contrast >= 7.0:1 and 1500ms reset to baseline
                idx_page.emulate_media(contrast="more")
                hc_danger_contrast = idx_page.evaluate(
                    "window.__wcagHelpers.elementContrast(document.getElementById('aud-metric-badge'))"
                )
                assert hc_danger_contrast >= 7.0
                idx_page.emulate_media(contrast="no-preference")
                idx_page.wait_for_function(
                    """() => {
                        const b = document.getElementById('aud-metric-badge');
                        return !b.classList.contains('explorer-metric-badge--danger') &&
                            !b.textContent.includes('Copy JSON failed');
                    }""",
                    timeout=3000,
                )

                # Missing navigator.clipboard API fallback check: execCommand fallback succeeds
                idx_page.evaluate(
                    """() => {
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: undefined
                        });
                    }"""
                )
                idx_page.locator("#tab-auditor").click()
                idx_page.locator("#aud-copy-btn").click()
                missing_clip_fallback_badge = idx_page.evaluate(
                    "document.getElementById('aud-metric-badge').textContent"
                )
                assert "Copy JSON succeeded" in missing_clip_fallback_badge
                assert "Copied to clipboard" in missing_clip_fallback_badge
                idx_page.wait_for_function(
                    "() => document.getElementById('aud-copy-btn').textContent === 'Copy JSON'",
                    timeout=3500,
                )

                # Missing navigator.clipboard API + failing execCommand check
                idx_page.evaluate(
                    """() => {
                        window.__origExecCommand = document.execCommand;
                        document.execCommand = () => false;
                    }"""
                )
                try:
                    idx_page.locator("#aud-copy-btn").click()
                    missing_clip_badge = idx_page.evaluate(
                        "document.getElementById('aud-metric-badge').textContent"
                    )
                    assert "Copy JSON failed" in missing_clip_badge
                    assert "Clipboard unavailable" in missing_clip_badge
                finally:
                    idx_page.evaluate(
                        """() => {
                            if (window.__origExecCommand !== undefined) {
                                document.execCommand = window.__origExecCommand;
                                delete window.__origExecCommand;
                            }
                        }"""
                    )

                # 4e-2. WCAG 2.2 SC 2.5.3 Label in Name: synced aria-label across all 7 copy buttons
                #       during success, failure (rejected & missing clipboard), rapid repeat clicks, and reset.
                all_seven_copy_buttons = [
                    (
                        None,
                        None,
                        ".hero-copy-btn",
                        ".hero-copy-status",
                        "Copy",
                        "Copy pip install commands",
                        "Install commands copied to clipboard.",
                        "Clipboard unavailable; select and copy manually.",
                    ),
                    (
                        "#tab-integration",
                        None,
                        "#ie-snippet-copy-btn",
                        "#ie-metric-badge",
                        "Copy Code",
                        "Copy Code — Copy scenario snippet",
                        "Copy Code succeeded — Copied to clipboard.",
                        "Copy Code failed — Clipboard unavailable",
                    ),
                    (
                        "#tab-integration",
                        "#ie-tab-json",
                        "#ie-copy-btn",
                        "#ie-metric-badge",
                        "Copy JSON",
                        "Copy JSON payload",
                        "Copy JSON succeeded — Copied to clipboard.",
                        "Copy JSON failed — Clipboard unavailable",
                    ),
                    (
                        "#tab-datamanager",
                        None,
                        "#cdm-snippet-copy-btn",
                        "#cdm-metric-badge",
                        "Copy Code",
                        "Copy Code — Copy Data Dictionary scenario snippet",
                        "Copy Code succeeded — Copied to clipboard.",
                        "Copy Code failed — Clipboard unavailable",
                    ),
                    (
                        "#tab-datamanager",
                        "#cdm-tab-json",
                        "#cdm-copy-btn",
                        "#cdm-metric-badge",
                        "Copy JSON",
                        "Copy JSON — Copy schema JSON",
                        "Copy JSON succeeded — Copied to clipboard.",
                        "Copy JSON failed — Clipboard unavailable",
                    ),
                    (
                        "#tab-auditor",
                        None,
                        "#aud-snippet-copy-btn",
                        "#aud-metric-badge",
                        "Copy Code",
                        "Copy Code — Copy compliance audit scenario snippet",
                        "Copy Code succeeded — Copied to clipboard.",
                        "Copy Code failed — Clipboard unavailable",
                    ),
                    (
                        "#tab-auditor",
                        "#aud-tab-json",
                        "#aud-copy-btn",
                        "#aud-metric-badge",
                        "Copy JSON",
                        "Copy JSON — Copy audit JSON",
                        "Copy JSON succeeded — Copied to clipboard.",
                        "Copy JSON failed — Clipboard unavailable",
                    ),
                ]

                # Wait for #aud-copy-btn to finish resetting from the missing-clipboard test above
                idx_page.wait_for_function(
                    "() => document.getElementById('aud-copy-btn').textContent === 'Copy JSON'",
                    timeout=3000,
                )

                # Test resolved clipboard across all 7 copy buttons (including rapid repeat click on hero button)
                idx_page.evaluate(
                    """() => {
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: { writeText: () => Promise.resolve() }
                        });
                    }"""
                )
                for (
                    persona_sel,
                    subtab_sel,
                    btn_sel,
                    status_sel,
                    base_text,
                    base_aria,
                    expected_ok_status,
                    _expected_fail_status,
                ) in all_seven_copy_buttons:
                    if persona_sel:
                        idx_page.locator(persona_sel).click()
                    if subtab_sel:
                        idx_page.locator(subtab_sel).click()
                    btn_loc = idx_page.locator(btn_sel)
                    btn_loc.click()
                    idx_page.wait_for_function(
                        f"() => document.querySelector({btn_sel!r}).textContent === 'Copied!'"
                    )
                    if btn_sel == ".hero-copy-btn":
                        # Rapid repeat click must not duplicate "Copied! - " prefix
                        btn_loc.click()
                        idx_page.wait_for_timeout(50)
                    copied_state = idx_page.evaluate(
                        f"""() => {{
                            const btn = document.querySelector({btn_sel!r});
                            const st = document.querySelector({status_sel!r});
                            return {{
                                text: btn.textContent,
                                ariaLabel: btn.getAttribute('aria-label'),
                                statusText: st ? st.textContent : ''
                            }};
                        }}"""
                    )
                    assert copied_state["text"] == "Copied!"
                    assert copied_state["ariaLabel"] == f"Copied! - {base_aria}"
                    assert expected_ok_status in copied_state["statusText"]

                # Wait for all 7 buttons (max 2000ms hero timer) to restore baseline text and aria-label
                for (
                    _persona_sel,
                    _subtab_sel,
                    btn_sel,
                    _status_sel,
                    base_text,
                    base_aria,
                    _expected_ok_status,
                    _expected_fail_status,
                ) in all_seven_copy_buttons:
                    idx_page.wait_for_function(
                        f"""() => {{
                            const btn = document.querySelector({btn_sel!r});
                            return btn.textContent === {base_text!r} &&
                                btn.getAttribute('aria-label') === {base_aria!r};
                        }}""",
                        timeout=3500,
                    )

                # Test rejected clipboard across all 7 copy buttons
                idx_page.evaluate(
                    """() => {
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: {
                                writeText: () => Promise.reject(
                                    new DOMException('Write permission denied.', 'NotAllowedError')
                                )
                            }
                        });
                    }"""
                )
                for (
                    persona_sel,
                    subtab_sel,
                    btn_sel,
                    status_sel,
                    base_text,
                    base_aria,
                    _expected_ok_status,
                    expected_fail_status,
                ) in all_seven_copy_buttons:
                    if persona_sel:
                        idx_page.locator(persona_sel).click()
                    if subtab_sel:
                        idx_page.locator(subtab_sel).click()
                    idx_page.locator(btn_sel).click()
                    idx_page.wait_for_function(
                        f"() => document.querySelector({btn_sel!r}).textContent === 'Copy failed'"
                    )
                    failed_state = idx_page.evaluate(
                        f"""() => {{
                            const btn = document.querySelector({btn_sel!r});
                            const st = document.querySelector({status_sel!r});
                            return {{
                                text: btn.textContent,
                                ariaLabel: btn.getAttribute('aria-label'),
                                statusText: st ? st.textContent : ''
                            }};
                        }}"""
                    )
                    assert failed_state["text"] == "Copy failed"
                    assert failed_state["ariaLabel"] == f"Copy failed - {base_aria}"
                    assert expected_fail_status in failed_state["statusText"]

                for (
                    _persona_sel,
                    _subtab_sel,
                    btn_sel,
                    _status_sel,
                    base_text,
                    base_aria,
                    _expected_ok_status,
                    _expected_fail_status,
                ) in all_seven_copy_buttons:
                    idx_page.wait_for_function(
                        f"""() => {{
                            const btn = document.querySelector({btn_sel!r});
                            return btn.textContent === {base_text!r} &&
                                btn.getAttribute('aria-label') === {base_aria!r};
                        }}""",
                        timeout=3500,
                    )

                # Test missing clipboard API on .hero-copy-btn: execCommand fallback succeeds
                idx_page.evaluate(
                    """() => {
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: undefined
                        });
                    }"""
                )
                idx_page.locator(".hero-copy-btn").click()
                idx_page.wait_for_function(
                    "() => document.querySelector('.hero-copy-btn').textContent === 'Copied!'"
                )
                hero_fallback_ok = idx_page.evaluate(
                    """() => ({
                        ariaLabel: document.querySelector('.hero-copy-btn').getAttribute('aria-label'),
                        statusText: document.querySelector('.hero-copy-status').textContent
                    })"""
                )
                assert hero_fallback_ok["ariaLabel"] == "Copied! - Copy pip install commands"
                assert "Install commands copied to clipboard." in hero_fallback_ok["statusText"]
                idx_page.wait_for_function(
                    """() => {
                        const btn = document.querySelector('.hero-copy-btn');
                        return btn.textContent === 'Copy' &&
                            btn.getAttribute('aria-label') === 'Copy pip install commands';
                    }""",
                    timeout=3500,
                )

                # Test missing clipboard API + failing execCommand on .hero-copy-btn
                idx_page.evaluate(
                    """() => {
                        document.execCommand = () => false;
                    }"""
                )
                idx_page.locator(".hero-copy-btn").click()
                idx_page.wait_for_function(
                    "() => document.querySelector('.hero-copy-btn').textContent === 'Copy failed'"
                )
                hero_missing = idx_page.evaluate(
                    """() => ({
                        ariaLabel: document.querySelector('.hero-copy-btn').getAttribute('aria-label'),
                        statusText: document.querySelector('.hero-copy-status').textContent
                    })"""
                )
                assert hero_missing["ariaLabel"] == "Copy failed - Copy pip install commands"
                assert "Clipboard unavailable" in hero_missing["statusText"]
                idx_page.wait_for_function(
                    """() => {
                        const btn = document.querySelector('.hero-copy-btn');
                        return btn.textContent === 'Copy' &&
                            btn.getAttribute('aria-label') === 'Copy pip install commands';
                    }""",
                    timeout=3500,
                )

                idx_page.wait_for_timeout(80)
                unhandled = idx_page.evaluate("window.__unhandledRejections")
                assert unhandled == [], f"Unhandled clipboard rejections detected: {unhandled}"
                assert idx_page_errors == [], (
                    f"Page errors detected on index.html: {idx_page_errors}"
                )

                # In-page anchor navigation (#documentation-overview) preserves active persona panel
                for persona_btn_id, panel_id in [
                    ("tab-datamanager", "panel-datamanager"),
                    ("tab-auditor", "panel-auditor"),
                ]:
                    idx_page.locator(f"#{persona_btn_id}").click()
                    idx_page.evaluate("window.location.hash = '#documentation-overview'")
                    idx_page.wait_for_timeout(50)
                    hash_state = idx_page.evaluate(
                        f"""() => {{
                            const tab = document.getElementById('{persona_btn_id}');
                            const panel = document.getElementById('{panel_id}');
                            return {{
                                hash: window.location.hash,
                                tabSelected: tab.getAttribute('aria-selected'),
                                panelHidden: panel.hasAttribute('hidden'),
                                integrationHidden: document.getElementById('panel-integration').hasAttribute('hidden')
                            }};
                        }}"""
                    )
                    assert hash_state["hash"] == "#documentation-overview"
                    assert hash_state["tabSelected"] == "true", (
                        f"#{persona_btn_id} lost selection on #documentation-overview hashchange"
                    )
                    assert hash_state["panelHidden"] is False, (
                        f"#{panel_id} was hidden on #documentation-overview hashchange"
                    )
                    assert hash_state["integrationHidden"] is True

                idx_page.close()
                _reset_context(restart_browser=True)

                # --------------------------------------------------------------
                # 5. Keyboard navigation: .toctree-checkbox switches, responsive
                #    drawers (1280x900, 375x812, 320x640, >82em), py-modindex
                #    img.toggler controls, and 4-mode :focus-visible outlines
                # --------------------------------------------------------------
                nav_page = context.new_page()
                nav_page.set_viewport_size({"width": 1280, "height": 900})
                nav_page.goto(
                    f"http://127.0.0.1:{port}/index.html",
                    wait_until="load",
                )
                nav_page.add_script_tag(content=contrast_helper_js)

                # 5a. Sequential Tab order & .toctree-checkbox switches on index.html
                first_tab_stop = None
                index_tabbed_switches: list[str] = []
                index_toc_drawer_stops = 0
                for step_idx in range(90):
                    nav_page.keyboard.press("Tab")
                    stop = nav_page.evaluate(
                        """() => {
                            const el = document.activeElement;
                            if (!el || el === document.body) return null;
                            return {
                                id: el.id || '',
                                cls: String(el.className || ''),
                                inToc: !!el.closest('.toc-drawer')
                            };
                        }"""
                    )
                    if step_idx == 0:
                        first_tab_stop = stop
                    if stop:
                        if stop["inToc"]:
                            index_toc_drawer_stops += 1
                        if (
                            "toctree-checkbox" in stop["cls"]
                            and stop["id"] not in index_tabbed_switches
                        ):
                            index_tabbed_switches.append(stop["id"])

                assert first_tab_stop is not None and "skip-to-content" in first_tab_stop["cls"], (
                    f"Expected .skip-to-content as first Tab stop, got {first_tab_stop}"
                )
                assert index_toc_drawer_stops == 0, (
                    f"Closed .toc-drawer at 1280x900 trapped {index_toc_drawer_stops} Tab stops"
                )

                expected_index_switches = nav_page.evaluate(
                    """() => Array.from(document.querySelectorAll('.toctree-checkbox'))
                        .filter((el) => el.getClientRects().length > 0)
                        .map((el) => ({
                            id: el.id,
                            role: el.getAttribute('role'),
                            label: el.getAttribute('aria-label') || '',
                            w: el.getBoundingClientRect().width,
                            h: el.getBoundingClientRect().height
                        }))"""
                )
                assert len(expected_index_switches) >= 9
                for sw_meta in expected_index_switches:
                    assert sw_meta["role"] == "switch"
                    assert sw_meta["label"]
                    assert sw_meta["w"] >= 32.0 and sw_meta["h"] >= 32.0
                assert index_tabbed_switches == [s["id"] for s in expected_index_switches]

                # Space and Enter toggle child <ul> and expose/hide nested switches in Tab order
                nested_parent = nav_page.locator("#toctree-checkbox-5")
                nested_parent.focus()
                assert (
                    nav_page.evaluate("document.getElementById('toctree-checkbox-5').checked")
                    is False
                )
                assert (
                    nav_page.evaluate(
                        "getComputedStyle(document.querySelector('#toctree-checkbox-5 ~ ul')).display"
                    )
                    == "none"
                )
                nav_page.keyboard.press("Enter")
                assert (
                    nav_page.evaluate("document.getElementById('toctree-checkbox-5').checked")
                    is True
                )
                assert (
                    nav_page.evaluate(
                        "getComputedStyle(document.querySelector('#toctree-checkbox-5 ~ ul')).display"
                    )
                    == "block"
                )
                assert (
                    nav_page.evaluate(
                        "document.querySelector('#toctree-checkbox-5 ~ ul .toctree-checkbox').getClientRects().length > 0"
                    )
                    is True
                )
                nav_page.keyboard.press("Space")
                assert (
                    nav_page.evaluate("document.getElementById('toctree-checkbox-5').checked")
                    is False
                )
                assert (
                    nav_page.evaluate(
                        "getComputedStyle(document.querySelector('#toctree-checkbox-5 ~ ul')).display"
                    )
                    == "none"
                )

                # Verify sequential Tab reaches every visible .toctree-checkbox on reference/api/imednet.html
                nav_page.goto(
                    f"http://127.0.0.1:{port}/reference/api/imednet.html",
                    wait_until="load",
                )
                api_visible_switches = nav_page.evaluate(
                    """() => Array.from(document.querySelectorAll('.toctree-checkbox'))
                        .filter((el) => el.getClientRects().length > 0)
                        .map((el) => el.id)"""
                )
                assert len(api_visible_switches) >= 10
                api_tabbed_switches: list[str] = []
                for _ in range(130):
                    nav_page.keyboard.press("Tab")
                    sw_id = nav_page.evaluate(
                        """() => {
                            const el = document.activeElement;
                            return el && el.classList.contains('toctree-checkbox') ? el.id : '';
                        }"""
                    )
                    if sw_id and sw_id not in api_tabbed_switches:
                        api_tabbed_switches.append(sw_id)
                assert api_tabbed_switches == api_visible_switches

                # 5b. Responsive drawers & triggers across 1280x800, 375x812, 320x640, and 1400x900
                nav_page.set_viewport_size({"width": 1280, "height": 800})
                nav_page.goto(
                    f"http://127.0.0.1:{port}/index.html",
                    wait_until="load",
                )
                nav_page.add_script_tag(content=contrast_helper_js)

                drawer_1280 = nav_page.evaluate(
                    """() => {
                        const sd = document.querySelector('.sidebar-drawer');
                        const td = document.querySelector('.toc-drawer');
                        const navTrigger = document.querySelector('.nav-overlay-icon');
                        const tocHdrTrigger = document.querySelector('.toc-header-icon');
                        const tocTrigger = document.querySelector('.toc-content-icon');
                        return {
                            sdVis: getComputedStyle(sd).visibility,
                            sdInert: sd.inert,
                            sdRole: sd.getAttribute('role'),
                            sdModal: sd.getAttribute('aria-modal'),
                            tdVis: getComputedStyle(td).visibility,
                            tdInert: td.inert,
                            tdRole: td.getAttribute('role'),
                            tdModal: td.getAttribute('aria-modal'),
                            mainInert: document.querySelector('.main').inert,
                            navTag: navTrigger.tagName,
                            navType: navTrigger.getAttribute('type'),
                            navRole: navTrigger.getAttribute('role'),
                            tocHdrTag: tocHdrTrigger.tagName,
                            tocHdrType: tocHdrTrigger.getAttribute('type'),
                            tocHdrRole: tocHdrTrigger.getAttribute('role'),
                            tocTag: tocTrigger.tagName,
                            tocType: tocTrigger.getAttribute('type'),
                            tocRole: tocTrigger.getAttribute('role'),
                            tocHasFor: tocTrigger.hasAttribute('for'),
                            tocTabIndex: tocTrigger.tabIndex,
                            tocControls: tocTrigger.getAttribute('aria-controls'),
                            tocExpanded: tocTrigger.getAttribute('aria-expanded'),
                            tocLabel: tocTrigger.getAttribute('aria-label') || ''
                        };
                    }"""
                )
                assert drawer_1280["sdVis"] == "visible" and drawer_1280["sdInert"] is False
                assert drawer_1280["sdRole"] is None and drawer_1280["sdModal"] is None
                assert drawer_1280["tdVis"] == "hidden" and drawer_1280["tdInert"] is True
                assert drawer_1280["tdRole"] is None and drawer_1280["tdModal"] is None
                assert drawer_1280["mainInert"] is False
                assert drawer_1280["navTag"] == "BUTTON" and drawer_1280["navType"] == "button"
                assert drawer_1280["navRole"] is None
                assert (
                    drawer_1280["tocHdrTag"] == "BUTTON" and drawer_1280["tocHdrType"] == "button"
                )
                assert drawer_1280["tocHdrRole"] is None
                assert drawer_1280["tocTag"] == "BUTTON" and drawer_1280["tocType"] == "button"
                assert drawer_1280["tocRole"] is None
                assert drawer_1280["tocHasFor"] is False
                assert drawer_1280["tocTabIndex"] == 0
                assert drawer_1280["tocControls"] == "furo-toc-drawer"
                assert drawer_1280["tocExpanded"] == "false"
                assert drawer_1280["tocLabel"]

                # Open .toc-drawer via Enter at 1280x800, verify modal dialog + sibling inert + close btn
                nav_page.locator(".toc-content-icon").focus()
                nav_page.keyboard.press("Enter")
                toc_open_state = nav_page.evaluate(
                    """() => {
                        const td = document.querySelector('.toc-drawer');
                        const closeBtn = td.querySelector('button.drawer-close-btn');
                        const trigger = document.querySelector('.toc-content-icon');
                        return {
                            checked: document.getElementById('__toc').checked,
                            vis: getComputedStyle(td).visibility,
                            inert: td.inert,
                            role: td.getAttribute('role'),
                            ariaModal: td.getAttribute('aria-modal'),
                            ariaLabel: Boolean(td.getAttribute('aria-label')),
                            closeBtnVisible: Boolean(
                                closeBtn && !closeBtn.hidden && closeBtn.getClientRects().length > 0
                            ),
                            mainInert: document.querySelector('.main').inert,
                            contentInert: document.querySelector('.main > .content').inert,
                            headerInert: document.querySelector('header.mobile-header').inert,
                            skipInert: document.querySelector('a.skip-to-content').inert,
                            sidebarInert: document.querySelector('.sidebar-drawer').inert,
                            expanded: trigger.getAttribute('aria-expanded'),
                            focusInside: td.contains(document.activeElement)
                        };
                    }"""
                )
                assert toc_open_state == {
                    "checked": True,
                    "vis": "visible",
                    "inert": False,
                    "role": "dialog",
                    "ariaModal": "true",
                    "ariaLabel": True,
                    "closeBtnVisible": True,
                    "mainInert": False,
                    "contentInert": True,
                    "headerInert": True,
                    "skipInert": True,
                    "sidebarInert": True,
                    "expanded": "true",
                    "focusInside": True,
                }
                # Press Tab 30 times and Shift+Tab 30 times inside open .toc-drawer at 1280x800
                for key_name in ("Tab", "Shift+Tab"):
                    for _ in range(30):
                        nav_page.keyboard.press(key_name)
                        inside_toc = nav_page.evaluate(
                            "document.querySelector('.toc-drawer').contains(document.activeElement)"
                        )
                        assert inside_toc is True, (
                            f"{key_name} escaped open .toc-drawer at 1280x800"
                        )

                # Verify Tab and Shift+Tab wrap cleanly between first (close btn) and last item
                toc_bounds_1280 = nav_page.evaluate(
                    """() => {
                        const td = document.querySelector('.toc-drawer');
                        const items = Array.from(td.querySelectorAll('a[href], button:not([disabled]):not([hidden]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'))
                            .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
                        items[items.length - 1].focus();
                        return {
                            count: items.length,
                            firstIsClose: items[0].classList.contains('drawer-close-btn')
                        };
                    }"""
                )
                assert toc_bounds_1280["count"] >= 2
                assert toc_bounds_1280["firstIsClose"] is True
                nav_page.keyboard.press("Tab")
                assert (
                    nav_page.evaluate(
                        """() => {
                            const td = document.querySelector('.toc-drawer');
                            const items = Array.from(td.querySelectorAll('a[href], button:not([disabled]):not([hidden]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'))
                                .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
                            return document.activeElement === items[0];
                        }"""
                    )
                    is True
                )
                nav_page.keyboard.press("Shift+Tab")
                assert (
                    nav_page.evaluate(
                        """() => {
                            const td = document.querySelector('.toc-drawer');
                            const items = Array.from(td.querySelectorAll('a[href], button:not([disabled]):not([hidden]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'))
                                .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
                            return document.activeElement === items[items.length - 1];
                        }"""
                    )
                    is True
                )
                nav_page.keyboard.press("Escape")
                nav_page.wait_for_timeout(280)
                toc_closed_state = nav_page.evaluate(
                    """() => {
                        const td = document.querySelector('.toc-drawer');
                        const trigger = document.querySelector('.toc-content-icon');
                        return {
                            checked: document.getElementById('__toc').checked,
                            vis: getComputedStyle(td).visibility,
                            inert: td.inert,
                            role: td.getAttribute('role'),
                            ariaModal: td.getAttribute('aria-modal'),
                            mainInert: document.querySelector('.main').inert,
                            contentInert: document.querySelector('.main > .content').inert,
                            sidebarInert: document.querySelector('.sidebar-drawer').inert,
                            expanded: trigger.getAttribute('aria-expanded'),
                            focusRestored: document.activeElement === trigger
                        };
                    }"""
                )
                assert toc_closed_state == {
                    "checked": False,
                    "vis": "hidden",
                    "inert": True,
                    "role": None,
                    "ariaModal": None,
                    "mainInert": False,
                    "contentInert": False,
                    "sidebarInert": False,
                    "expanded": "false",
                    "focusRestored": True,
                }

                # Verify inline button.drawer-close-btn and backdrop .toc-overlay restore trigger focus
                nav_page.keyboard.press("Space")
                assert nav_page.evaluate("document.getElementById('__toc').checked") is True
                nav_page.locator(".toc-drawer button.drawer-close-btn").click()
                nav_page.wait_for_timeout(280)
                assert nav_page.evaluate("document.getElementById('__toc').checked") is False
                assert (
                    nav_page.evaluate(
                        "document.activeElement === document.querySelector('.toc-content-icon')"
                    )
                    is True
                )

                nav_page.keyboard.press("Space")
                assert nav_page.evaluate("document.getElementById('__toc').checked") is True
                nav_page.locator("label.toc-overlay").click(position={"x": 20, "y": 20})
                nav_page.wait_for_timeout(280)
                assert nav_page.evaluate("document.getElementById('__toc').checked") is False
                assert (
                    nav_page.evaluate(
                        "document.activeElement === document.querySelector('.toc-content-icon')"
                    )
                    is True
                )

                # Reopen via Space and verify TOC link click focuses destination heading (NOT trigger)
                nav_page.keyboard.press("Space")
                assert nav_page.evaluate("document.getElementById('__toc').checked") is True
                nav_page.locator(".toc-drawer .toc-tree a").nth(1).click()
                nav_page.wait_for_timeout(30)
                idx_toc_nav = nav_page.evaluate(
                    """() => {
                        const ae = document.activeElement;
                        const cs = ae ? getComputedStyle(ae) : null;
                        return {
                            checked: document.getElementById('__toc').checked,
                            tocInert: document.querySelector('.toc-drawer').inert,
                            mainInert: document.querySelector('.main').inert,
                            isHeading: Boolean(ae && /^H[1-6]$/.test(ae.tagName)),
                            tabindex: ae ? ae.getAttribute('tabindex') : null,
                            focusVisible: Boolean(ae && ae.matches(':focus-visible')),
                            outlineStyle: cs ? cs.outlineStyle : '',
                            outlineWidth: cs ? cs.outlineWidth : ''
                        };
                    }"""
                )
                assert idx_toc_nav == {
                    "checked": False,
                    "tocInert": True,
                    "mainInert": False,
                    "isHeading": True,
                    "tabindex": "-1",
                    "focusVisible": True,
                    "outlineStyle": "solid",
                    "outlineWidth": "2px",
                }

                # Mobile viewports (375x812 and 320x640): both drawers closed, 0 off-screen Tab stops
                for vp_w, vp_h in ((375, 812), (320, 640)):
                    nav_page.set_viewport_size({"width": vp_w, "height": vp_h})
                    nav_page.wait_for_timeout(280)
                    closed_mobile = nav_page.evaluate(
                        """() => {
                            const sd = document.querySelector('.sidebar-drawer');
                            const td = document.querySelector('.toc-drawer');
                            const navBtn = document.querySelector('.nav-overlay-icon');
                            const tocBtn = document.querySelector('.toc-header-icon');
                            return {
                                sdVis: getComputedStyle(sd).visibility,
                                sdInert: sd.inert,
                                sdRole: sd.getAttribute('role'),
                                tdVis: getComputedStyle(td).visibility,
                                tdInert: td.inert,
                                tdRole: td.getAttribute('role'),
                                navTag: navBtn.tagName,
                                tocTag: tocBtn.tagName
                            };
                        }"""
                    )
                    assert closed_mobile == {
                        "sdVis": "hidden",
                        "sdInert": True,
                        "sdRole": None,
                        "tdVis": "hidden",
                        "tdInert": True,
                        "tdRole": None,
                        "navTag": "BUTTON",
                        "tocTag": "BUTTON",
                    }, f"{vp_w}x{vp_h} closed drawers mismatch: {closed_mobile}"

                    # Press Tab 15 times and confirm 0 stops land inside closed drawers
                    nav_page.evaluate("document.activeElement && document.activeElement.blur()")
                    for _ in range(15):
                        nav_page.keyboard.press("Tab")
                        in_closed = nav_page.evaluate(
                            """() => {
                                const el = document.activeElement;
                                return !!(
                                    el && (el.closest('.sidebar-drawer') || el.closest('.toc-drawer'))
                                );
                            }"""
                        )
                        assert in_closed is False, (
                            f"Closed drawer trapped Tab stop at {vp_w}x{vp_h}"
                        )

                    # Keyboard toggle #__navigation and #__toc, verify 30x Tab/Shift+Tab trap, close via btn & Escape
                    for trig_sel, input_id, drawer_sel, inactive_sel in (
                        (".nav-overlay-icon", "__navigation", ".sidebar-drawer", ".toc-drawer"),
                        (".toc-header-icon", "__toc", ".toc-drawer", ".sidebar-drawer"),
                    ):
                        nav_page.locator(trig_sel).focus()
                        nav_page.keyboard.press("Space")
                        opened = nav_page.evaluate(
                            f"""() => {{
                                const dr = document.querySelector('{drawer_sel}');
                                const tr = document.querySelector('{trig_sel}');
                                const closeBtn = dr.querySelector('button.drawer-close-btn');
                                return {{
                                    checked: document.getElementById('{input_id}').checked,
                                    vis: getComputedStyle(dr).visibility,
                                    inert: dr.inert,
                                    role: dr.getAttribute('role'),
                                    ariaModal: dr.getAttribute('aria-modal'),
                                    closeBtnVisible: Boolean(
                                        closeBtn && !closeBtn.hidden && closeBtn.getClientRects().length > 0
                                    ),
                                    mainInert: document.querySelector('.main').inert,
                                    contentInert: document.querySelector('.main > .content').inert,
                                    headerInert: document.querySelector('header.mobile-header').inert,
                                    skipInert: document.querySelector('a.skip-to-content').inert,
                                    inactiveInert: document.querySelector('{inactive_sel}').inert,
                                    expanded: tr.getAttribute('aria-expanded'),
                                    focusInside: dr.contains(document.activeElement)
                                }};
                            }}"""
                        )
                        assert opened == {
                            "checked": True,
                            "vis": "visible",
                            "inert": False,
                            "role": "dialog",
                            "ariaModal": "true",
                            "closeBtnVisible": True,
                            "mainInert": drawer_sel == ".sidebar-drawer",
                            "contentInert": True,
                            "headerInert": True,
                            "skipInert": True,
                            "inactiveInert": True,
                            "expanded": "true",
                            "focusInside": True,
                        }
                        # Press Tab and Shift+Tab 30 times inside open drawer at 320x640 / 375x812
                        for key_name in ("Tab", "Shift+Tab"):
                            for _ in range(30):
                                nav_page.keyboard.press(key_name)
                                inside_dr = nav_page.evaluate(
                                    f"document.querySelector('{drawer_sel}').contains(document.activeElement)"
                                )
                                assert inside_dr is True, (
                                    f"{key_name} escaped open {drawer_sel} at {vp_w}x{vp_h}"
                                )

                        # Verify Tab and Shift+Tab wrap inside open modal drawer on mobile
                        nav_page.evaluate(
                            f"""() => {{
                                const dr = document.querySelector('{drawer_sel}');
                                const items = Array.from(dr.querySelectorAll('a[href], button:not([disabled]):not([hidden]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'))
                                    .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
                                items[items.length - 1].focus();
                            }}"""
                        )
                        nav_page.keyboard.press("Tab")
                        assert (
                            nav_page.evaluate(
                                f"""() => {{
                                    const dr = document.querySelector('{drawer_sel}');
                                    const items = Array.from(dr.querySelectorAll('a[href], button:not([disabled]):not([hidden]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'))
                                        .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
                                    return document.activeElement === items[0];
                                }}"""
                            )
                            is True
                        )
                        nav_page.keyboard.press("Shift+Tab")
                        assert (
                            nav_page.evaluate(
                                f"""() => {{
                                    const dr = document.querySelector('{drawer_sel}');
                                    const items = Array.from(dr.querySelectorAll('a[href], button:not([disabled]):not([hidden]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'))
                                        .filter((el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
                                    return document.activeElement === items[items.length - 1];
                                }}"""
                            )
                            is True
                        )
                        # Close via inline button.drawer-close-btn -> restores trigger focus
                        nav_page.locator(f"{drawer_sel} button.drawer-close-btn").click()
                        assert (
                            nav_page.evaluate(f"document.getElementById('{input_id}').checked")
                            is False
                        )
                        assert (
                            nav_page.evaluate(
                                f"document.activeElement === document.querySelector('{trig_sel}')"
                            )
                            is True
                        )

                        # Reopen and close via Escape -> restores trigger focus
                        nav_page.keyboard.press("Enter")
                        assert (
                            nav_page.evaluate(f"document.getElementById('{input_id}').checked")
                            is True
                        )
                        nav_page.keyboard.press("Escape")
                        assert (
                            nav_page.evaluate(f"document.getElementById('{input_id}').checked")
                            is False
                        )
                        assert (
                            nav_page.evaluate(f"document.querySelector('{drawer_sel}').inert")
                            is True
                        )
                        assert nav_page.evaluate("document.querySelector('.main').inert") is False
                        assert (
                            nav_page.evaluate(
                                f"document.activeElement === document.querySelector('{trig_sel}')"
                            )
                            is True
                        )

                # Wide desktop (> 82em = 1400x900) leaves both drawers visible, non-inert, and landmark-clean
                nav_page.set_viewport_size({"width": 1400, "height": 900})
                nav_page.wait_for_timeout(50)
                wide_drawers = nav_page.evaluate(
                    """() => {
                        const sd = document.querySelector('.sidebar-drawer');
                        const td = document.querySelector('.toc-drawer');
                        return {
                            sdVis: getComputedStyle(sd).visibility,
                            sdInert: sd.inert,
                            sdRole: sd.getAttribute('role'),
                            sdModal: sd.getAttribute('aria-modal'),
                            sdCloseHidden: sd.querySelector('button.drawer-close-btn').hidden,
                            tdVis: getComputedStyle(td).visibility,
                            tdInert: td.inert,
                            tdRole: td.getAttribute('role'),
                            tdModal: td.getAttribute('aria-modal'),
                            tdCloseHidden: td.querySelector('button.drawer-close-btn').hidden,
                            mainInert: document.querySelector('.main').inert
                        };
                    }"""
                )
                assert wide_drawers == {
                    "sdVis": "visible",
                    "sdInert": False,
                    "sdRole": None,
                    "sdModal": None,
                    "sdCloseHidden": True,
                    "tdVis": "visible",
                    "tdInert": False,
                    "tdRole": None,
                    "tdModal": None,
                    "tdCloseHidden": True,
                    "mainInert": False,
                }

                # Deep CLI TOC anchor navigation on how-to/cli.html at 1280x800 and 320x640
                nav_page.goto(
                    f"http://127.0.0.1:{port}/how-to/cli.html",
                    wait_until="load",
                )
                for cli_w, cli_h, cli_trig in (
                    (1280, 800, ".toc-content-icon"),
                    (320, 640, ".toc-header-icon"),
                ):
                    nav_page.set_viewport_size({"width": cli_w, "height": cli_h})
                    nav_page.evaluate("globalThis.scrollTo({ top: 0, behavior: 'instant' })")
                    nav_page.wait_for_timeout(60)
                    nav_page.locator(cli_trig).click()
                    assert nav_page.evaluate("document.getElementById('__toc').checked") is True
                    deep_toc_link = nav_page.locator(
                        '.toc-drawer .toc-tree a[href="#path-segment-validation-and-exit-codes"]'
                    )
                    deep_toc_link.focus()
                    nav_page.keyboard.press("Enter")
                    cli_heading_state = nav_page.evaluate(
                        """() => {
                            const sec = document.getElementById('path-segment-validation-and-exit-codes');
                            const ae = document.activeElement;
                            const r = ae ? ae.getBoundingClientRect() : null;
                            const mh = document.querySelector('header.mobile-header');
                            const mhBottom = mh && getComputedStyle(mh).display !== 'none'
                                ? mh.getBoundingClientRect().bottom
                                : 0;
                            const cs = ae ? getComputedStyle(ae) : null;
                            return {
                                checked: document.getElementById('__toc').checked,
                                mainInert: document.querySelector('.main').inert,
                                contentInert: document.querySelector('.main > .content').inert,
                                tocInert: document.querySelector('.toc-drawer').inert,
                                hash: globalThis.location.hash,
                                inSection: Boolean(sec && ae && sec.contains(ae)),
                                tag: ae ? ae.tagName : '',
                                tabindex: ae ? ae.getAttribute('tabindex') : null,
                                focusVisible: Boolean(ae && ae.matches(':focus-visible')),
                                outlineStyle: cs ? cs.outlineStyle : '',
                                outlineWidth: cs ? cs.outlineWidth : '',
                                inViewport: Boolean(
                                    r && r.top >= mhBottom - 1 && r.bottom <= globalThis.innerHeight + 1
                                ),
                                scrollY: globalThis.scrollY
                            };
                        }"""
                    )
                    assert cli_heading_state["checked"] is False
                    assert cli_heading_state["mainInert"] is False
                    assert cli_heading_state["contentInert"] is False
                    assert cli_heading_state["tocInert"] is True
                    assert cli_heading_state["hash"] == "#path-segment-validation-and-exit-codes"
                    assert cli_heading_state["inSection"] is True
                    assert cli_heading_state["tag"] in {"H2", "H3", "H4"}
                    assert cli_heading_state["tabindex"] == "-1"
                    assert cli_heading_state["focusVisible"] is True
                    assert cli_heading_state["outlineStyle"] == "solid"
                    assert cli_heading_state["outlineWidth"] == "2px"
                    assert cli_heading_state["inViewport"] is True, (
                        f"Destination heading off-screen at {cli_w}x{cli_h}: {cli_heading_state}"
                    )
                    assert cli_heading_state["scrollY"] > 1000

                    # Next Tab stays inside #path-segment-validation-and-exit-codes without resetting to page top
                    nav_page.keyboard.press("Tab")
                    next_tab_cli = nav_page.evaluate(
                        """() => {
                            const sec = document.getElementById('path-segment-validation-and-exit-codes');
                            const ae = document.activeElement;
                            return {
                                inTargetSection: Boolean(sec && ae && sec.contains(ae)),
                                scrollY: globalThis.scrollY
                            };
                        }"""
                    )
                    assert next_tab_cli["inTargetSection"] is True, (
                        f"Next Tab left #path-segment-validation-and-exit-codes at {cli_w}x{cli_h}: {next_tab_cli}"
                    )
                    assert next_tab_cli["scrollY"] > 1000

                # 5c. py-modindex.html: .no-toc triggers skipped & 5 img.toggler controls
                nav_page.set_viewport_size({"width": 1280, "height": 900})
                nav_page.goto(
                    f"http://127.0.0.1:{port}/py-modindex.html",
                    wait_until="load",
                )
                nav_page.add_script_tag(content=contrast_helper_js)

                no_toc_audit = nav_page.evaluate(
                    """() => {
                        const hdr = document.querySelector('.toc-header-icon');
                        const cnt = document.querySelector('.toc-content-icon');
                        return {
                            hdrNoToc: hdr.classList.contains('no-toc'),
                            cntNoToc: cnt.classList.contains('no-toc'),
                            hdrDisplay: getComputedStyle(hdr).display,
                            cntDisplay: getComputedStyle(cnt).display,
                            hdrHasTabindex: hdr.hasAttribute('tabindex'),
                            cntHasTabindex: cnt.hasAttribute('tabindex')
                        };
                    }"""
                )
                assert no_toc_audit == {
                    "hdrNoToc": True,
                    "cntNoToc": True,
                    "hdrDisplay": "none",
                    "cntDisplay": "none",
                    "hdrHasTabindex": False,
                    "cntHasTabindex": False,
                }

                togglers_meta = nav_page.evaluate(
                    """() => Array.from(document.querySelectorAll('img.toggler')).map((img) => {
                        const num = img.id.replace(/^toggle-/, '');
                        return {
                            id: img.id,
                            tabIndex: img.tabIndex,
                            role: img.getAttribute('role'),
                            expanded: img.getAttribute('aria-expanded'),
                            label: img.getAttribute('aria-label') || '',
                            alt: img.getAttribute('alt'),
                            rowCount: document.querySelectorAll('tr.cg-' + num).length
                        };
                    })"""
                )
                assert len(togglers_meta) == 5
                total_toggled_rows = sum(item["rowCount"] for item in togglers_meta)
                assert total_toggled_rows >= 191, (
                    f"Expected >= 191 module rows across 5 img.toggler groups, got {total_toggled_rows}"
                )
                expected_pkgs = {
                    "apache_airflow_providers_imednet",
                    "imednet",
                    "imednet_sinks",
                    "imednet_tui",
                    "imednet_workflows",
                }
                assert {item["label"] for item in togglers_meta} == {
                    f"Toggle {pkg} submodules" for pkg in expected_pkgs
                }

                for item in togglers_meta:
                    tid = item["id"]
                    num = tid.replace("toggle-", "")
                    assert item["tabIndex"] == 0
                    assert item["role"] == "button"
                    assert item["expanded"] == "true"
                    assert item["alt"] == "-"

                    loc = nav_page.locator(f"#{tid}")
                    loc.focus()
                    nav_page.keyboard.press("Enter")
                    collapsed_check = nav_page.evaluate(
                        f"""() => {{
                            const img = document.getElementById('{tid}');
                            const rows = Array.from(document.querySelectorAll('tr.cg-{num}'));
                            return {{
                                expanded: img.getAttribute('aria-expanded'),
                                alt: img.getAttribute('alt'),
                                allHidden: rows.length > 0 && rows.every((r) => getComputedStyle(r).display === 'none')
                            }};
                        }}"""
                    )
                    assert collapsed_check == {
                        "expanded": "false",
                        "alt": "+",
                        "allHidden": True,
                    }

                    nav_page.keyboard.press("Space")
                    expanded_check = nav_page.evaluate(
                        f"""() => {{
                            const img = document.getElementById('{tid}');
                            const rows = Array.from(document.querySelectorAll('tr.cg-{num}'));
                            return {{
                                expanded: img.getAttribute('aria-expanded'),
                                alt: img.getAttribute('alt'),
                                allVisible: rows.length > 0 && rows.every((r) => getComputedStyle(r).display !== 'none')
                            }};
                        }}"""
                    )
                    assert expanded_check == {
                        "expanded": "true",
                        "alt": "-",
                        "allVisible": True,
                    }

                # WCAG 2.2 SC 2.5.8 target size (>= 24x24, C42 25x25 box), link spacing,
                # and pointer click toggling across desktop and mobile viewports
                for mod_vp_w, mod_vp_h in ((1280, 900), (375, 667), (320, 640)):
                    nav_page.set_viewport_size({"width": mod_vp_w, "height": mod_vp_h})
                    nav_page.evaluate("globalThis.scrollTo({ top: 0, behavior: 'auto' })")
                    nav_page.wait_for_timeout(50)

                    viewport_geometry = nav_page.evaluate(
                        """() => {
                            const togglers = Array.from(document.querySelectorAll('img.toggler'));
                            const visibleLinks = Array.from(
                                document.querySelectorAll('table.domainindex-table a[href]')
                            ).filter((a) => a.getClientRects().length > 0);

                            return togglers.map((img) => {
                                const rect = img.getBoundingClientRect();
                                const cs = getComputedStyle(img);
                                const cell = img.closest('td');
                                const cellRect = cell.getBoundingClientRect();
                                const cellCs = getComputedStyle(cell);
                                const row = img.closest('tr');
                                const rowLink = row.querySelector('td:nth-of-type(2) a');
                                const rowLinkRect = rowLink.getBoundingClientRect();

                                const overlapsAnyLink = visibleLinks.some((a) => {
                                    const ar = a.getBoundingClientRect();
                                    return (
                                        rect.right > ar.left + 0.01 &&
                                        rect.left < ar.right - 0.01 &&
                                        rect.bottom > ar.top + 0.01 &&
                                        rect.top < ar.bottom - 0.01
                                    );
                                });
                                const overlapsOtherToggler = togglers.some((other) => {
                                    if (other === img) return false;
                                    const or = other.getBoundingClientRect();
                                    return (
                                        rect.right > or.left + 0.01 &&
                                        rect.left < or.right - 0.01 &&
                                        rect.bottom > or.top + 0.01 &&
                                        rect.top < or.bottom - 0.01
                                    );
                                });

                                return {
                                    id: img.id,
                                    width: rect.width,
                                    height: rect.height,
                                    display: cs.display,
                                    boxSizing: cs.boxSizing,
                                    contentWidth: cs.width,
                                    contentHeight: cs.height,
                                    paddingTop: cs.paddingTop,
                                    paddingLeft: cs.paddingLeft,
                                    cellWidth: cellRect.width,
                                    cellWhiteSpace: cellCs.whiteSpace,
                                    linkGap: rowLinkRect.left - rect.right,
                                    overlapsAnyLink,
                                    overlapsOtherToggler
                                };
                            });
                        }"""
                    )
                    assert len(viewport_geometry) == 5
                    for geo in viewport_geometry:
                        assert geo["width"] >= 24.0 and geo["height"] >= 24.0, (
                            f"{mod_vp_w}x{mod_vp_h} {geo['id']} target box {geo['width']}x{geo['height']} < 24x24"
                        )
                        assert abs(geo["width"] - 25.0) < 0.5 and abs(geo["height"] - 25.0) < 0.5, (
                            f"{mod_vp_w}x{mod_vp_h} {geo['id']} expected 25x25 box, got {geo['width']}x{geo['height']}"
                        )
                        assert geo["display"] == "inline-block"
                        assert geo["boxSizing"] == "content-box"
                        assert geo["contentWidth"] == "11px" and geo["contentHeight"] == "11px"
                        assert geo["paddingTop"] == "7px" and geo["paddingLeft"] == "7px"
                        assert geo["cellWidth"] >= 28.0, (
                            f"{mod_vp_w}x{mod_vp_h} {geo['id']} cell width {geo['cellWidth']} < 28px"
                        )
                        assert geo["cellWhiteSpace"] == "nowrap"
                        assert geo["linkGap"] >= 2.0, (
                            f"{mod_vp_w}x{mod_vp_h} {geo['id']} link gap {geo['linkGap']}px too tight"
                        )
                        assert geo["overlapsAnyLink"] is False, (
                            f"{mod_vp_w}x{mod_vp_h} {geo['id']} overlaps adjacent link"
                        )
                        assert geo["overlapsOtherToggler"] is False, (
                            f"{mod_vp_w}x{mod_vp_h} {geo['id']} overlaps another toggler"
                        )

                    for item in togglers_meta:
                        tid = item["id"]
                        num = tid.replace("toggle-", "")
                        toggler_loc = nav_page.locator(f"#{tid}")
                        toggler_loc.click()
                        click_collapsed = nav_page.evaluate(
                            f"""() => {{
                                const img = document.getElementById('{tid}');
                                const rect = img.getBoundingClientRect();
                                const rowLink = img.closest('tr').querySelector('td:nth-of-type(2) a');
                                const rowLinkRect = rowLink.getBoundingClientRect();
                                const rows = Array.from(document.querySelectorAll('tr.cg-{num}'));
                                return {{
                                    width: rect.width,
                                    height: rect.height,
                                    linkGap: rowLinkRect.left - rect.right,
                                    expanded: img.getAttribute('aria-expanded'),
                                    alt: img.getAttribute('alt'),
                                    endsWithPlus: (img.getAttribute('src') || '').endsWith('plus.png'),
                                    allHidden: rows.length > 0 && rows.every((r) => getComputedStyle(r).display === 'none')
                                }};
                            }}"""
                        )
                        assert (
                            click_collapsed["width"] >= 24.0 and click_collapsed["height"] >= 24.0
                        )
                        assert click_collapsed["linkGap"] >= 2.0
                        assert click_collapsed["expanded"] == "false"
                        assert click_collapsed["alt"] == "+"
                        assert click_collapsed["endsWithPlus"] is True
                        assert click_collapsed["allHidden"] is True

                        toggler_loc.click()
                        click_expanded = nav_page.evaluate(
                            f"""() => {{
                                const img = document.getElementById('{tid}');
                                const rect = img.getBoundingClientRect();
                                const rows = Array.from(document.querySelectorAll('tr.cg-{num}'));
                                return {{
                                    width: rect.width,
                                    height: rect.height,
                                    expanded: img.getAttribute('aria-expanded'),
                                    alt: img.getAttribute('alt'),
                                    endsWithMinus: (img.getAttribute('src') || '').endsWith('minus.png'),
                                    allVisible: rows.length > 0 && rows.every((r) => getComputedStyle(r).display !== 'none')
                                }};
                            }}"""
                        )
                        assert click_expanded["width"] >= 24.0 and click_expanded["height"] >= 24.0
                        assert click_expanded["expanded"] == "true"
                        assert click_expanded["alt"] == "-"
                        assert click_expanded["endsWithMinus"] is True
                        assert click_expanded["allVisible"] is True

                nav_page.set_viewport_size({"width": 1280, "height": 900})
                nav_page.evaluate("globalThis.scrollTo({ top: 0, behavior: 'auto' })")

                # Verify inline style="display: none" hides dead toggles (no !important on display)
                inline_hide_check = nav_page.evaluate(
                    """() => {
                        const img = document.getElementById('toggle-1');
                        img.style.display = 'none';
                        const hiddenDisplay = getComputedStyle(img).display;
                        img.style.display = '';
                        const restoredDisplay = getComputedStyle(img).display;
                        return { hiddenDisplay, restoredDisplay };
                    }"""
                )
                assert inline_hide_check == {
                    "hiddenDisplay": "none",
                    "restoredDisplay": "inline-block",
                }

                # Verify forced-colors 1px border expands content-box target to 27x27 without shrinking 11x11 icon
                nav_page.emulate_media(forced_colors="active")
                fc_toggler_box = nav_page.evaluate(
                    """() => {
                        const img = document.getElementById('toggle-1');
                        const rect = img.getBoundingClientRect();
                        const cs = getComputedStyle(img);
                        return {
                            width: rect.width,
                            height: rect.height,
                            contentWidth: cs.width,
                            contentHeight: cs.height
                        };
                    }"""
                )
                assert abs(fc_toggler_box["width"] - 27.0) < 0.5
                assert abs(fc_toggler_box["height"] - 27.0) < 0.5
                assert fc_toggler_box["contentWidth"] == "11px"
                assert fc_toggler_box["contentHeight"] == "11px"
                nav_page.emulate_media(forced_colors="none")

                # 5d. 4-mode :focus-visible outlines (light, dark, prefers-contrast: more, forced-colors)
                outline_helper_js = """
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
                nav_page.add_script_tag(content=outline_helper_js)

                def _focus_toggle_via_keyboard(page: Any, sel: str) -> dict[str, Any]:
                    page.locator(sel).wait_for(state="visible")
                    # Wait for responsive drawer matchMedia/resize handlers to clear
                    # any ancestor `inert` attribute after viewport changes.
                    page.wait_for_function(
                        f"() => {{ const el = document.querySelector({sel!r}); return Boolean(el && !el.closest('[inert]')); }}"
                    )
                    for attempt in range(4):
                        page.evaluate(
                            "() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }"
                        )
                        page.keyboard.press("Tab" if attempt > 0 else "Shift")
                        page.locator(sel).focus()
                        page.keyboard.press("Shift")
                        try:
                            page.wait_for_function(
                                f"() => {{ const el = document.querySelector({sel!r}); return Boolean(el && document.activeElement === el && el.matches(':focus-visible')); }}",
                                timeout=2500,
                            )
                            break
                        except playwright_timeout_error:
                            if attempt == 3:
                                raise
                    return page.evaluate(f"window.__checkToggleOutline({sel!r})")

                for theme in ("light", "dark"):
                    nav_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                    mod_out = _focus_toggle_via_keyboard(nav_page, "#toggle-1")
                    assert mod_out["matches"] is True
                    assert mod_out["style"] == "solid" and mod_out["width"] == "2px"
                    assert mod_out["contrast"] >= 4.5

                nav_page.emulate_media(contrast="more")
                for theme in ("light", "dark"):
                    nav_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                    mod_hc = _focus_toggle_via_keyboard(nav_page, "#toggle-1")
                    assert mod_hc["matches"] is True
                    assert mod_hc["style"] == "solid" and mod_hc["width"] == "2px"
                    assert mod_hc["contrast"] >= 7.0
                nav_page.emulate_media(contrast="no-preference")

                nav_page.emulate_media(forced_colors="active")
                sys_hl_mod = nav_page.evaluate(
                    """() => {
                        const p = document.createElement('span');
                        p.style.cssText = 'forced-color-adjust: none !important; outline: 2px solid Highlight !important; display: none;';
                        document.body.appendChild(p);
                        const c = getComputedStyle(p).outlineColor;
                        p.remove();
                        return c;
                    }"""
                )
                mod_fc = _focus_toggle_via_keyboard(nav_page, "#toggle-1")
                assert mod_fc["matches"] is True
                assert mod_fc["style"] == "solid" and mod_fc["width"] == "2px"
                assert mod_fc["color"] == sys_hl_mod
                nav_page.emulate_media(forced_colors="none")

                nav_page.goto(
                    f"http://127.0.0.1:{port}/index.html",
                    wait_until="load",
                )
                nav_page.add_script_tag(content=contrast_helper_js)
                nav_page.add_script_tag(content=outline_helper_js)

                for theme in ("light", "dark"):
                    nav_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                    nav_page.set_viewport_size({"width": 1280, "height": 900})
                    for sel in ("#toctree-checkbox-1", ".toc-content-icon"):
                        res = _focus_toggle_via_keyboard(nav_page, sel)
                        assert res["matches"] is True
                        assert res["style"] == "solid" and res["width"] == "2px"
                        assert res["contrast"] >= 4.5
                    nav_page.set_viewport_size({"width": 375, "height": 812})
                    for sel in (".nav-overlay-icon", ".toc-header-icon"):
                        res = _focus_toggle_via_keyboard(nav_page, sel)
                        assert res["matches"] is True
                        assert res["style"] == "solid" and res["width"] == "2px"
                        assert res["contrast"] >= 4.5

                nav_page.emulate_media(contrast="more")
                for theme in ("light", "dark"):
                    nav_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                    nav_page.set_viewport_size({"width": 1280, "height": 900})
                    for sel in ("#toctree-checkbox-1", ".toc-content-icon"):
                        res = _focus_toggle_via_keyboard(nav_page, sel)
                        assert res["matches"] is True
                        assert res["style"] == "solid" and res["width"] == "2px"
                        assert res["contrast"] >= 7.0
                    nav_page.set_viewport_size({"width": 375, "height": 812})
                    for sel in (".nav-overlay-icon", ".toc-header-icon"):
                        res = _focus_toggle_via_keyboard(nav_page, sel)
                        assert res["matches"] is True
                        assert res["style"] == "solid" and res["width"] == "2px"
                        assert res["contrast"] >= 7.0
                nav_page.emulate_media(contrast="no-preference")

                nav_page.emulate_media(forced_colors="active")
                sys_hl_idx = nav_page.evaluate(
                    """() => {
                        const p = document.createElement('span');
                        p.style.cssText = 'forced-color-adjust: none !important; outline: 2px solid Highlight !important; display: none;';
                        document.body.appendChild(p);
                        const c = getComputedStyle(p).outlineColor;
                        p.remove();
                        return c;
                    }"""
                )
                nav_page.set_viewport_size({"width": 1280, "height": 900})
                for sel in ("#toctree-checkbox-1", ".toc-content-icon"):
                    res = _focus_toggle_via_keyboard(nav_page, sel)
                    assert res["matches"] is True
                    assert res["style"] == "solid" and res["width"] == "2px"
                    assert res["color"] == sys_hl_idx
                nav_page.set_viewport_size({"width": 375, "height": 812})
                for sel in (".nav-overlay-icon", ".toc-header-icon"):
                    res = _focus_toggle_via_keyboard(nav_page, sel)
                    assert res["matches"] is True
                    assert res["style"] == "solid" and res["width"] == "2px"
                    assert res["color"] == sys_hl_idx
                nav_page.emulate_media(forced_colors="none")
                nav_page.close()
                _reset_context()
                nav_page = context.new_page()

                # 5e. Overflowing .table-wrapper focusable region & :focus-visible outline on mobile
                nav_page.set_viewport_size({"width": 375, "height": 812})
                nav_page.goto(
                    f"http://127.0.0.1:{port}/reference/configuration.html",
                    wait_until="load",
                )
                nav_page.add_script_tag(content=contrast_helper_js)
                nav_page.add_script_tag(content=outline_helper_js)
                table_region_audit = nav_page.evaluate(
                    """() => {
                        const wrappers = Array.from(document.querySelectorAll('.table-wrapper'));
                        const overflowing = wrappers.filter((w) => w.clientWidth > 0 && w.scrollWidth > w.clientWidth);
                        if (!overflowing.length) return { count: 0 };
                        const first = overflowing[0];
                        first.id = 'test-overflow-table-wrapper';
                        return {
                            count: overflowing.length,
                            tabindex: first.getAttribute('tabindex'),
                            role: first.getAttribute('role'),
                            label: first.getAttribute('aria-label') || ''
                        };
                    }"""
                )
                assert table_region_audit["count"] >= 1, (
                    "Expected >= 1 overflowing .table-wrapper on reference/configuration.html at 375px"
                )
                assert table_region_audit["tabindex"] == "0"
                assert table_region_audit["role"] == "region"
                assert table_region_audit["label"]
                nav_page.locator("#test-overflow-table-wrapper").focus()
                nav_page.keyboard.press("Shift")
                tbl_focus_std = nav_page.evaluate(
                    "window.__checkToggleOutline('#test-overflow-table-wrapper')"
                )
                assert tbl_focus_std["matches"] is True
                assert tbl_focus_std["style"] == "solid" and tbl_focus_std["width"] == "2px"
                assert tbl_focus_std["contrast"] >= 4.5

                nav_page.emulate_media(forced_colors="active")
                nav_page.locator("#test-overflow-table-wrapper").focus()
                nav_page.keyboard.press("Shift")
                tbl_focus_fc = nav_page.evaluate(
                    "window.__checkToggleOutline('#test-overflow-table-wrapper')"
                )
                assert tbl_focus_fc["matches"] is True
                assert tbl_focus_fc["style"] == "solid" and tbl_focus_fc["width"] == "2px"
                nav_page.emulate_media(forced_colors="none")

                nav_page.close()
                _reset_context(restart_browser=True)

                # --------------------------------------------------------------
                # 6. Scroll-padding-top (C43), Shift+Tab SC 2.4.11 visibility &
                #    a.back-to-top SC 2.4.7 focus transfer across 5 viewports
                # --------------------------------------------------------------
                nav_page = context.new_page()
                cdp_session = context.new_cdp_session(nav_page)
                cdp_session.send("Page.enable")
                try:
                    # 5a. Reduced-motion scroll-behavior & smooth back-to-top check at 1280x900
                    nav_page.set_viewport_size({"width": 1280, "height": 900})
                    nav_page.emulate_media(reduced_motion="no-preference")
                    nav_page.goto(
                        f"http://127.0.0.1:{port}/index.html",
                        wait_until="load",
                    )
                    default_scroll_styles = nav_page.evaluate(
                        """() => ({
                            html: getComputedStyle(document.documentElement).scrollBehavior,
                            sidebar: getComputedStyle(document.querySelector('.sidebar-scroll')).scrollBehavior,
                            toc: getComputedStyle(document.querySelector('.toc-scroll')).scrollBehavior
                        })"""
                    )
                    assert default_scroll_styles == {
                        "html": "smooth",
                        "sidebar": "smooth",
                        "toc": "smooth",
                    }

                    # Smooth scroll + focus transfer on index.html with #panel-auditor active
                    nav_page.locator("#tab-auditor").click()
                    nav_page.evaluate("globalThis.scrollTo({ top: 900, behavior: 'auto' })")
                    nav_page.wait_for_timeout(40)
                    nav_page.evaluate("globalThis.scrollTo({ top: 550, behavior: 'auto' })")
                    nav_page.wait_for_function(
                        "() => getComputedStyle(document.querySelector('a.back-to-top')).display === 'flex'"
                    )
                    nav_page.locator("a.back-to-top").focus()
                    nav_page.keyboard.press("Enter")
                    nav_page.wait_for_function("() => window.scrollY === 0", timeout=4000)
                    smooth_btt = nav_page.evaluate(
                        """() => {
                            const mc = document.getElementById('furo-main-content');
                            const cs = getComputedStyle(mc);
                            return {
                                hash: window.location.hash,
                                activeId: document.activeElement && document.activeElement.id,
                                focusVisible: mc.matches(':focus-visible'),
                                outlineStyle: cs.outlineStyle,
                                outlineWidth: cs.outlineWidth,
                                outlineOffset: cs.outlineOffset,
                                auditorSelected: document.getElementById('tab-auditor').getAttribute('aria-selected'),
                                auditorHidden: document.getElementById('panel-auditor').hasAttribute('hidden')
                            };
                        }"""
                    )
                    assert smooth_btt == {
                        "hash": "#panel-auditor",
                        "activeId": "furo-main-content",
                        "focusVisible": True,
                        "outlineStyle": "solid",
                        "outlineWidth": "2px",
                        "outlineOffset": "2px",
                        "auditorSelected": "true",
                        "auditorHidden": False,
                    }

                    # Forced-colors focus ring on #furo-main-content:focus-visible (2px solid Highlight)
                    nav_page.emulate_media(forced_colors="active")
                    fc_main_ring = nav_page.evaluate(
                        """() => {
                            const probe = document.createElement('span');
                            probe.style.cssText =
                                'forced-color-adjust: none !important; outline: 2px solid Highlight !important; display: none;';
                            document.body.appendChild(probe);
                            const sysHighlight = getComputedStyle(probe).outlineColor;
                            probe.remove();

                            const mc = document.getElementById('furo-main-content');
                            const cs = getComputedStyle(mc);
                            return {
                                matches: mc.matches(':focus-visible'),
                                style: cs.outlineStyle,
                                width: cs.outlineWidth,
                                offset: cs.outlineOffset,
                                color: cs.outlineColor,
                                sysHighlight
                            };
                        }"""
                    )
                    assert fc_main_ring["matches"] is True
                    assert fc_main_ring["style"] == "solid"
                    assert fc_main_ring["width"] == "2px"
                    assert fc_main_ring["offset"] == "2px"
                    assert fc_main_ring["color"] == fc_main_ring["sysHighlight"]
                    nav_page.emulate_media(forced_colors="none")

                    # Reduced-motion scroll-behavior: auto & .skip-to-content preservation of #panel-auditor
                    nav_page.emulate_media(reduced_motion="reduce")
                    reduced_scroll_styles = nav_page.evaluate(
                        """() => ({
                            html: getComputedStyle(document.documentElement).scrollBehavior,
                            sidebar: getComputedStyle(document.querySelector('.sidebar-scroll')).scrollBehavior,
                            toc: getComputedStyle(document.querySelector('.toc-scroll')).scrollBehavior
                        })"""
                    )
                    assert reduced_scroll_styles == {
                        "html": "auto",
                        "sidebar": "auto",
                        "toc": "auto",
                    }

                    nav_page.locator("#tab-auditor").click()
                    nav_page.evaluate("globalThis.scrollTo({ top: 700, behavior: 'auto' })")
                    nav_page.locator("a.skip-to-content").focus()
                    nav_page.keyboard.press("Enter")
                    skip_state = nav_page.evaluate(
                        """() => {
                            const mc = document.getElementById('furo-main-content');
                            const cs = getComputedStyle(mc);
                            return {
                                scrollY: window.scrollY,
                                activeId: document.activeElement && document.activeElement.id,
                                focusVisible: mc.matches(':focus-visible'),
                                outlineStyle: cs.outlineStyle,
                                outlineWidth: cs.outlineWidth,
                                auditorSelected: document.getElementById('tab-auditor').getAttribute('aria-selected'),
                                auditorHidden: document.getElementById('panel-auditor').hasAttribute('hidden')
                            };
                        }"""
                    )
                    assert skip_state["scrollY"] == 0
                    assert skip_state["activeId"] == "furo-main-content"
                    assert skip_state["focusVisible"] is True
                    assert skip_state["outlineStyle"] == "solid"
                    assert skip_state["outlineWidth"] == "2px"
                    assert skip_state["auditorSelected"] == "true"
                    assert skip_state["auditorHidden"] is False

                    # 5b. Exhaustive 5-viewport audit: scroll-padding-top, Shift+Tab SC 2.4.11,
                    #     and a.back-to-top SC 2.4.7 + SC 2.4.3 Tab order
                    viewport_matrix = [
                        ("320x640@16px", 320, 640, 16, "96px"),
                        ("640x450@16px", 640, 450, 16, "96px"),
                        ("768x600@16px", 768, 600, 16, "96px"),
                        ("1280x900@16px", 1280, 900, 16, "56px"),
                        ("1280x900@32px", 1280, 900, 32, "192px"),
                    ]
                    audit_pages = [
                        "index.html",
                        "how-to/cli.html",
                        "tutorials/quick_start.html",
                        "reference/VPAT.html",
                    ]
                    traversed_pre_regions = 0

                    for vp_label, vp_w, vp_h, std_fs, expected_padding in viewport_matrix:
                        cdp_session.detach()
                        nav_page.close()
                        _reset_context()
                        nav_page = context.new_page()
                        nav_page.emulate_media(reduced_motion="reduce")
                        cdp_session = context.new_cdp_session(nav_page)
                        cdp_session.send("Page.enable")
                        nav_page.set_viewport_size({"width": vp_w, "height": vp_h})
                        cdp_session.send(
                            "Page.setFontSizes",
                            {"fontSizes": {"standard": std_fs, "fixed": std_fs}},
                        )

                        for rel_page in audit_pages:
                            nav_page.goto(
                                f"http://127.0.0.1:{port}/{rel_page}",
                                wait_until="load",
                            )
                            page_meta = nav_page.evaluate(
                                """() => {
                                    const mc = document.getElementById('furo-main-content');
                                    return {
                                        scrollPaddingTop: getComputedStyle(document.documentElement).scrollPaddingTop,
                                        mainTabindex: mc ? mc.getAttribute('tabindex') : null
                                    };
                                }"""
                            )
                            assert page_meta["scrollPaddingTop"] == expected_padding, (
                                f"{vp_label} {rel_page} scroll-padding-top={page_meta['scrollPaddingTop']!r} "
                                f"!= {expected_padding!r}"
                            )
                            assert page_meta["mainTabindex"] == "-1", (
                                f"{vp_label} {rel_page} #furo-main-content missing tabindex='-1'"
                            )

                            # Reverse Shift+Tab traversal on representative long pages
                            if rel_page in ("index.html", "how-to/cli.html"):
                                nav_page.evaluate(
                                    "globalThis.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'auto' })"
                                )
                                nav_page.locator("footer a").last.focus()
                                checked_stops = 0
                                obscured_stops: list[dict[str, object]] = []

                                for _ in range(55):
                                    nav_page.keyboard.press("Shift+Tab")
                                    stop_info = nav_page.evaluate(
                                        """() => {
                                            const el = document.activeElement;
                                            if (!el || el === document.body) return { done: true };
                                            if (el.classList.contains('skip-to-content')) return { done: true };
                                            if (!el.closest('.content')) return { skip: true };
                                            const r = el.getBoundingClientRect();
                                            if (r.width <= 0 || r.height <= 0) return { skip: true };

                                            const mh = document.querySelector('header.mobile-header');
                                            const mhR = mh && getComputedStyle(mh).display !== 'none'
                                                ? mh.getBoundingClientRect()
                                                : null;
                                            const btt = document.querySelector('a.back-to-top');
                                            const bttR = btt && getComputedStyle(btt).display !== 'none'
                                                ? btt.getBoundingClientRect()
                                                : null;
                                            const isBtt = !!el.closest('a.back-to-top');

                                            const completelyUnderMh = !!(
                                                mhR && r.bottom <= mhR.bottom + 0.5 && r.top < mhR.bottom
                                            );
                                            const completelyUnderBtt = !!(
                                                !isBtt &&
                                                bttR &&
                                                r.left >= bttR.left - 0.5 &&
                                                r.right <= bttR.right + 0.5 &&
                                                r.top >= bttR.top - 0.5 &&
                                                r.bottom <= bttR.bottom + 0.5
                                            );

                                            // Multi-point hit-test across visible box intersection
                                            const vx0 = Math.max(1, r.left + 1);
                                            const vx1 = Math.min(window.innerWidth - 2, r.right - 1);
                                            const vy0 = Math.max(1, r.top + 1);
                                            const vy1 = Math.min(window.innerHeight - 2, r.bottom - 1);
                                            let anyUncoveredPoint = false;
                                            if (vx1 >= vx0 && vy1 >= vy0) {
                                                for (const fx of [0.2, 0.5, 0.8]) {
                                                    for (const fy of [0.2, 0.5, 0.8]) {
                                                        const px = vx0 + (vx1 - vx0) * fx;
                                                        const py = vy0 + (vy1 - vy0) * fy;
                                                        const hit = document.elementFromPoint(px, py);
                                                        if (
                                                            hit &&
                                                            !hit.closest('header.mobile-header') &&
                                                            (isBtt || !hit.closest('a.back-to-top'))
                                                        ) {
                                                            anyUncoveredPoint = true;
                                                        }
                                                    }
                                                }
                                            }

                                            return {
                                                tag: el.tagName,
                                                id: el.id,
                                                cls: el.className,
                                                top: Math.round(r.top),
                                                bottom: Math.round(r.bottom),
                                                mhBottom: mhR ? Math.round(mhR.bottom) : 0,
                                                completelyObscured:
                                                    completelyUnderMh || completelyUnderBtt || !anyUncoveredPoint
                                            };
                                        }"""
                                    )
                                    if stop_info.get("done"):
                                        break
                                    if stop_info.get("skip"):
                                        continue
                                    checked_stops += 1
                                    if stop_info.get("tag") == "PRE":
                                        traversed_pre_regions += 1
                                    if stop_info.get("completelyObscured"):
                                        obscured_stops.append(stop_info)

                                assert checked_stops >= 8, (
                                    f"Expected >= 8 Shift+Tab stops inside .content on {vp_label} {rel_page}, "
                                    f"got {checked_stops}"
                                )
                                assert obscured_stops == [], (
                                    f"SC 2.4.11 obscured Shift+Tab stops on {vp_label} {rel_page}: {obscured_stops}"
                                )

                            # Back-to-top Enter activation & subsequent Tab focus order (SC 2.4.7 & SC 2.4.3)
                            if rel_page == "index.html":
                                nav_page.locator("#tab-auditor").click()
                            nav_page.evaluate(
                                "globalThis.scrollTo({ top: Math.min(900, document.documentElement.scrollHeight), behavior: 'auto' })"
                            )
                            nav_page.wait_for_timeout(30)
                            nav_page.evaluate("globalThis.scrollTo({ top: 300, behavior: 'auto' })")
                            nav_page.wait_for_function(
                                "() => getComputedStyle(document.querySelector('a.back-to-top')).display === 'flex'"
                            )
                            hash_before = nav_page.evaluate("window.location.hash")
                            nav_page.locator("a.back-to-top").focus()
                            nav_page.keyboard.press("Enter")

                            btt_check = nav_page.evaluate(
                                """() => {
                                    const mc = document.getElementById('furo-main-content');
                                    const cs = getComputedStyle(mc);
                                    return {
                                        scrollY: window.scrollY,
                                        hash: window.location.hash,
                                        activeId: document.activeElement && document.activeElement.id,
                                        focusVisible: mc.matches(':focus-visible'),
                                        outlineStyle: cs.outlineStyle,
                                        outlineWidth: cs.outlineWidth,
                                        outlineOffset: cs.outlineOffset
                                    };
                                }"""
                            )
                            assert btt_check == {
                                "scrollY": 0,
                                "hash": hash_before,
                                "activeId": "furo-main-content",
                                "focusVisible": True,
                                "outlineStyle": "solid",
                                "outlineWidth": "2px",
                                "outlineOffset": "2px",
                            }, f"{vp_label} {rel_page} back-to-top failed: {btt_check}"

                            if rel_page == "index.html":
                                auditor_preserved = nav_page.evaluate(
                                    """() => ({
                                        selected: document.getElementById('tab-auditor').getAttribute('aria-selected'),
                                        hidden: document.getElementById('panel-auditor').hasAttribute('hidden')
                                    })"""
                                )
                                assert auditor_preserved == {"selected": "true", "hidden": False}

                            nav_page.keyboard.press("Tab")
                            next_tab_inside_main = nav_page.evaluate(
                                """() => {
                                    const mc = document.getElementById('furo-main-content');
                                    const ae = document.activeElement;
                                    return Boolean(mc && ae && ae !== mc && mc.contains(ae));
                                }"""
                            )
                            assert next_tab_inside_main is True, (
                                f"{vp_label} {rel_page} Tab after back-to-top did not focus first control inside #furo-main-content"
                            )

                    assert traversed_pre_regions >= 1, (
                        "Expected Shift+Tab audit to traverse overflowing pre[tabindex='0'] code regions"
                    )
                finally:
                    cdp_session.send(
                        "Page.setFontSizes",
                        {"fontSizes": {"standard": 16, "fixed": 16}},
                    )
                    cdp_session.detach()
                    nav_page.close()

                # --------------------------------------------------------------
                # 7. Sphinx link aria-labels, Furo .headerlink focus visibility,
                #    [source] anchor geometry, & 4-mode [docs]/[source]/¶ outlines
                # --------------------------------------------------------------
                from scripts.validate_docs import _parse_html_file

                all_built_html = sorted(html_dir.rglob("*.html"))
                static_headerlink_count = 0
                static_source_count = 0
                static_backlink_count = 0
                generic_hl_labels = {
                    "Permalink to this heading",
                    "Permalink to this definition",
                    "Permalink to this table",
                    "Permalink to this code",
                    "Permalink to this image",
                    "Permalink to this toctree",
                    "Permalink to",
                }
                for built_page in all_built_html:
                    parsed_built = _parse_html_file(built_page)
                    rel_built = built_page.relative_to(html_dir)
                    for hl_href, hl_aria in parsed_built.headerlinks:
                        static_headerlink_count += 1
                        assert hl_aria and hl_aria not in generic_hl_labels, (
                            f"{rel_built} {hl_href} has missing/generic aria-label: {hl_aria!r}"
                        )
                        assert (
                            hl_aria.startswith("Permalink to ")
                            and hl_aria.removeprefix("Permalink to ").strip()
                        ), f"{rel_built} {hl_href} invalid permalink aria-label: {hl_aria!r}"
                    for src_href, src_aria, has_src_cls in parsed_built.source_links:
                        static_source_count += 1
                        assert has_src_cls is True, (
                            f"{rel_built} {src_href} missing .viewcode-source-link class"
                        )
                        assert src_aria and src_aria.startswith("[source] for "), (
                            f"{rel_built} {src_href} invalid [source] aria-label: {src_aria!r}"
                        )
                    if rel_built.parts[0] == "_modules" and rel_built.name != "index.html":
                        for back_href, back_aria in parsed_built.backlink_labels:
                            static_backlink_count += 1
                            assert back_aria and back_aria.startswith("[docs] for "), (
                                f"{rel_built} {back_href} invalid [docs] aria-label: {back_aria!r}"
                            )

                assert static_headerlink_count >= 4000
                assert static_source_count >= 1400
                assert static_backlink_count >= 1300

                # Duplicate section heading disambiguation on reference/cli_reference.html
                cli_parsed = _parse_html_file(html_dir / "reference" / "cli_reference.html")
                cli_pos_labels = [
                    lbl
                    for _href, lbl in cli_parsed.headerlinks
                    if lbl and "Positional Arguments" in lbl
                ]
                assert len(cli_pos_labels) >= 2
                assert len(set(cli_pos_labels)) == len(cli_pos_labels), (
                    f"Duplicate Positional Arguments headerlink labels on reference/cli_reference.html: {cli_pos_labels}"
                )

                _reset_context(restart_browser=True)
                link_page = context.new_page()
                try:
                    link_page.set_viewport_size({"width": 1280, "height": 800})

                    # 7a. Zero a.headerlink elements compute visibility: hidden
                    sample_headerlink_pages = (
                        "index.html",
                        "how-to/cli.html",
                        "explanation/schema_validation.html",
                        "explanation/parsing.html",
                        "reference/api/imednet.auth.html",
                    )
                    for sample_rel in sample_headerlink_pages:
                        link_page.goto(
                            f"http://127.0.0.1:{port}/{sample_rel}",
                            wait_until="load",
                        )
                        hl_vis_audit = link_page.evaluate(
                            """() => {
                                const links = Array.from(document.querySelectorAll('a.headerlink'));
                                const hidden = links.filter((a) => getComputedStyle(a).visibility === 'hidden');
                                const unlabeled = links.filter((a) => !(a.getAttribute('aria-label') || '').trim());
                                const resting = links[0] ? getComputedStyle(links[0]) : null;
                                return {
                                    total: links.length,
                                    hiddenCount: hidden.length,
                                    unlabeledCount: unlabeled.length,
                                    firstVisibility: resting ? resting.visibility : null,
                                    firstOpacity: resting ? resting.opacity : null
                                };
                            }"""
                        )
                        assert hl_vis_audit["total"] >= 1, f"Expected headerlinks on {sample_rel}"
                        assert hl_vis_audit["hiddenCount"] == 0, (
                            f"{sample_rel} still has visibility:hidden headerlinks: {hl_vis_audit}"
                        )
                        assert hl_vis_audit["unlabeledCount"] == 0
                        assert hl_vis_audit["firstVisibility"] == "visible"
                        assert hl_vis_audit["firstOpacity"] == "0"

                    # 7b. Sequential Tab focus into heading, API definition, and table caption headerlinks
                    #     + [source] outer anchor non-zero bounding box & 4-mode :focus-visible outlines
                    link_page.goto(
                        f"http://127.0.0.1:{port}/reference/api/imednet.auth.html",
                        wait_until="load",
                    )
                    link_page.add_script_tag(content=contrast_helper_js)
                    link_page.add_script_tag(content=outline_helper_js)

                    # Tab from last control before h1 > a.headerlink into h1 > a.headerlink
                    link_page.evaluate(
                        """() => {
                            const h1Link = document.querySelector('h1 > a.headerlink');
                            h1Link.id = 'test-h1-headerlink';
                            const focusables = Array.from(
                                document.querySelectorAll('a[href], button:not(:disabled), input:not(:disabled), [tabindex="0"]')
                            ).filter((el) => {
                                const cs = getComputedStyle(el);
                                const r = el.getBoundingClientRect();
                                return cs.visibility !== 'hidden' && cs.display !== 'none' && (r.width > 0 || r.height > 0);
                            });
                            const idx = focusables.indexOf(h1Link);
                            if (idx > 0) focusables[idx - 1].focus();
                        }"""
                    )
                    link_page.keyboard.press("Tab")
                    h1_tab_check = link_page.evaluate(
                        """() => {
                            const el = document.getElementById('test-h1-headerlink');
                            const cs = getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return {
                                isFocused: document.activeElement === el,
                                opacity: cs.opacity,
                                display: cs.display,
                                width: r.width,
                                height: r.height,
                                label: el.getAttribute('aria-label') || '',
                                outline: window.__checkToggleOutline('#test-h1-headerlink')
                            };
                        }"""
                    )
                    assert h1_tab_check["isFocused"] is True
                    assert h1_tab_check["opacity"] == "1"
                    assert h1_tab_check["display"] == "inline-flex"
                    assert h1_tab_check["width"] >= 24.0 and h1_tab_check["height"] >= 24.0
                    assert h1_tab_check["label"].startswith("Permalink to ")
                    assert h1_tab_check["outline"]["matches"] is True
                    assert (
                        h1_tab_check["outline"]["style"] == "solid"
                        and h1_tab_check["outline"]["width"] == "2px"
                    )
                    assert h1_tab_check["outline"]["contrast"] >= 4.5

                    # API definition dt#imednet.auth.api_key.ApiKeyAuth: [source] geometry + focus -> Tab -> ¶
                    api_dt_geom = link_page.evaluate(
                        """() => {
                            const dt = document.getElementById('imednet.auth.api_key.ApiKeyAuth');
                            const srcA = dt.querySelector('a.viewcode-source-link');
                            const srcSpan = srcA.querySelector('.viewcode-link');
                            const hl = dt.querySelector('a.headerlink');
                            srcA.id = 'test-apikey-source-link';
                            hl.id = 'test-apikey-headerlink';
                            const aRect = srcA.getBoundingClientRect();
                            const spanRect = srcSpan.getBoundingClientRect();
                            const hlRect = hl.getBoundingClientRect();
                            const glyphRange = document.createRange();
                            glyphRange.selectNodeContents(hl);
                            const glyphRect = glyphRange.getBoundingClientRect();
                            const aCs = getComputedStyle(srcA);
                            const spanCs = getComputedStyle(srcSpan);
                            const hlCs = getComputedStyle(hl);
                            return {
                                aWidth: aRect.width,
                                aHeight: aRect.height,
                                spanWidth: spanRect.width,
                                widthDiff: Math.abs(aRect.width - spanRect.width),
                                textIndent: aCs.textIndent,
                                spanFloat: spanCs.float,
                                hlWidth: hlRect.width,
                                hlHeight: hlRect.height,
                                hlDisplay: hlCs.display,
                                hlTextIndent: hlCs.textIndent,
                                hlLeft: hlRect.left,
                                hlRight: hlRect.right,
                                glyphLeft: glyphRect.left,
                                glyphRight: glyphRect.right,
                                srcLabel: srcA.getAttribute('aria-label') || '',
                                hlLabel: hl.getAttribute('aria-label') || ''
                            };
                        }"""
                    )
                    assert api_dt_geom["aWidth"] >= 40, f"Collapsed [source] anchor: {api_dt_geom}"
                    assert api_dt_geom["aHeight"] >= 24.0, (
                        f"Undersized [source] anchor height: {api_dt_geom}"
                    )
                    assert api_dt_geom["widthDiff"] <= 2.0, (
                        f"Outer [source] anchor width diverges from inner span: {api_dt_geom}"
                    )
                    assert api_dt_geom["textIndent"] == "0px"
                    assert api_dt_geom["spanFloat"] == "none"
                    assert api_dt_geom["hlWidth"] >= 24.0 and api_dt_geom["hlHeight"] >= 24.0, (
                        f"Undersized signature permalink target: {api_dt_geom}"
                    )
                    assert api_dt_geom["hlDisplay"] == "inline-flex"
                    assert api_dt_geom["hlTextIndent"] == "0px"
                    assert (
                        api_dt_geom["glyphLeft"] >= api_dt_geom["hlLeft"] - 0.5
                        and api_dt_geom["glyphRight"] <= api_dt_geom["hlRight"] + 0.5
                    ), f"Signature ¶ glyph misaligned outside hit box: {api_dt_geom}"
                    assert api_dt_geom["srcLabel"] == "[source] for imednet.auth.api_key.ApiKeyAuth"
                    assert api_dt_geom["hlLabel"] == "Permalink to imednet.auth.api_key.ApiKeyAuth"

                    # Focus preceding tabbable before [source], Tab into [source], then Tab into ¶
                    link_page.evaluate(
                        """() => {
                            const srcA = document.getElementById('test-apikey-source-link');
                            srcA.scrollIntoView({ block: 'center' });
                            const focusables = Array.from(
                                document.querySelectorAll('a[href], button:not(:disabled), input:not(:disabled), [tabindex="0"]')
                            ).filter((el) => {
                                const cs = getComputedStyle(el);
                                const r = el.getBoundingClientRect();
                                return cs.visibility !== 'hidden' && cs.display !== 'none' && (r.width > 0 || r.height > 0);
                            });
                            const idx = focusables.indexOf(srcA);
                            if (idx > 0) focusables[idx - 1].focus();
                        }"""
                    )
                    link_page.keyboard.press("Tab")
                    src_tab_check = link_page.evaluate(
                        """() => {
                            const srcA = document.getElementById('test-apikey-source-link');
                            const hl = document.getElementById('test-apikey-headerlink');
                            return {
                                isFocused: document.activeElement === srcA,
                                siblingHlOpacity: getComputedStyle(hl).opacity,
                                outline: window.__checkToggleOutline('#test-apikey-source-link')
                            };
                        }"""
                    )
                    assert src_tab_check["isFocused"] is True
                    assert src_tab_check["siblingHlOpacity"] == "1"
                    assert src_tab_check["outline"]["matches"] is True
                    assert (
                        src_tab_check["outline"]["style"] == "solid"
                        and src_tab_check["outline"]["width"] == "2px"
                    )
                    assert src_tab_check["outline"]["contrast"] >= 4.5

                    link_page.keyboard.press("Tab")
                    dt_hl_tab_check = link_page.evaluate(
                        """() => {
                            const hl = document.getElementById('test-apikey-headerlink');
                            return {
                                isFocused: document.activeElement === hl,
                                opacity: getComputedStyle(hl).opacity,
                                outline: window.__checkToggleOutline('#test-apikey-headerlink')
                            };
                        }"""
                    )
                    assert dt_hl_tab_check["isFocused"] is True
                    assert dt_hl_tab_check["opacity"] == "1"
                    assert dt_hl_tab_check["outline"]["matches"] is True
                    assert (
                        dt_hl_tab_check["outline"]["style"] == "solid"
                        and dt_hl_tab_check["outline"]["width"] == "2px"
                    )
                    assert dt_hl_tab_check["outline"]["contrast"] >= 4.5

                    # 4-mode focus-visible verification on ApiKeyAuth [source] and ¶
                    for sel in ("#test-apikey-source-link", "#test-apikey-headerlink"):
                        for theme in ("light", "dark"):
                            link_page.evaluate(
                                f"document.body.setAttribute('data-theme', '{theme}')"
                            )
                            link_page.locator(sel).focus()
                            link_page.keyboard.press("Shift")
                            std_out = link_page.evaluate(f"window.__checkToggleOutline('{sel}')")
                            assert std_out["matches"] is True
                            assert std_out["style"] == "solid" and std_out["width"] == "2px"
                            assert std_out["contrast"] >= 4.5

                        link_page.emulate_media(contrast="more")
                        for theme in ("light", "dark"):
                            link_page.evaluate(
                                f"document.body.setAttribute('data-theme', '{theme}')"
                            )
                            link_page.locator(sel).focus()
                            link_page.keyboard.press("Shift")
                            hc_out = link_page.evaluate(f"window.__checkToggleOutline('{sel}')")
                            assert hc_out["matches"] is True
                            assert hc_out["style"] == "solid" and hc_out["width"] == "2px"
                            assert hc_out["contrast"] >= 7.0
                        link_page.emulate_media(contrast="no-preference")

                        link_page.emulate_media(forced_colors="active")
                        fc_hl_color = link_page.evaluate(
                            """() => {
                                const p = document.createElement('span');
                                p.style.cssText = 'forced-color-adjust: none !important; outline: 2px solid Highlight !important; display: none;';
                                document.body.appendChild(p);
                                const c = getComputedStyle(p).outlineColor;
                                p.remove();
                                return c;
                            }"""
                        )
                        link_page.locator(sel).focus()
                        link_page.keyboard.press("Shift")
                        fc_out = link_page.evaluate(f"window.__checkToggleOutline('{sel}')")
                        assert fc_out["matches"] is True
                        assert fc_out["style"] == "solid" and fc_out["width"] == "2px"
                        assert fc_out["color"] == fc_hl_color
                        link_page.emulate_media(forced_colors="none")

                    link_page.evaluate("document.body.setAttribute('data-theme', 'light')")

                    # Guide page :noindex: [source] anchor geometry on explanation/parsing.html
                    link_page.goto(
                        f"http://127.0.0.1:{port}/explanation/parsing.html",
                        wait_until="load",
                    )
                    parsing_src_geom = link_page.evaluate(
                        """() => {
                            const srcA = document.querySelector('a.viewcode-source-link');
                            const srcSpan = srcA ? srcA.querySelector('.viewcode-link') : null;
                            if (!srcA || !srcSpan) return null;
                            const aRect = srcA.getBoundingClientRect();
                            const spanRect = srcSpan.getBoundingClientRect();
                            return {
                                aWidth: aRect.width,
                                aHeight: aRect.height,
                                spanWidth: spanRect.width,
                                widthDiff: Math.abs(aRect.width - spanRect.width),
                                label: srcA.getAttribute('aria-label') || ''
                            };
                        }"""
                    )
                    assert parsing_src_geom is not None
                    assert parsing_src_geom["aWidth"] >= 40
                    assert parsing_src_geom["aHeight"] >= 24.0
                    assert parsing_src_geom["widthDiff"] <= 2.0
                    assert parsing_src_geom["label"].startswith("[source] for imednet.")

                    # Table caption a.headerlink sequential Tab focus on explanation/schema_validation.html
                    link_page.goto(
                        f"http://127.0.0.1:{port}/explanation/schema_validation.html",
                        wait_until="load",
                    )
                    link_page.add_script_tag(content=contrast_helper_js)
                    link_page.add_script_tag(content=outline_helper_js)
                    link_page.evaluate(
                        """() => {
                            const capHl = document.querySelector('table > caption > a.headerlink');
                            capHl.id = 'test-caption-headerlink';
                            capHl.scrollIntoView({ block: 'center' });
                            const focusables = Array.from(
                                document.querySelectorAll('a[href], button:not(:disabled), input:not(:disabled), [tabindex="0"]')
                            ).filter((el) => {
                                const cs = getComputedStyle(el);
                                const r = el.getBoundingClientRect();
                                return cs.visibility !== 'hidden' && cs.display !== 'none' && (r.width > 0 || r.height > 0);
                            });
                            const idx = focusables.indexOf(capHl);
                            if (idx > 0) focusables[idx - 1].focus();
                        }"""
                    )
                    link_page.keyboard.press("Tab")
                    cap_tab_check = link_page.evaluate(
                        """() => {
                            const el = document.getElementById('test-caption-headerlink');
                            const r = el.getBoundingClientRect();
                            return {
                                isFocused: document.activeElement === el,
                                opacity: getComputedStyle(el).opacity,
                                width: r.width,
                                height: r.height,
                                label: el.getAttribute('aria-label') || '',
                                outline: window.__checkToggleOutline('#test-caption-headerlink')
                            };
                        }"""
                    )
                    assert cap_tab_check["isFocused"] is True
                    assert cap_tab_check["opacity"] == "1"
                    assert cap_tab_check["width"] >= 24.0 and cap_tab_check["height"] >= 24.0
                    assert cap_tab_check["label"].startswith("Permalink to ")
                    assert cap_tab_check["label"] != "Permalink to this table"
                    assert cap_tab_check["outline"]["matches"] is True
                    assert (
                        cap_tab_check["outline"]["style"] == "solid"
                        and cap_tab_check["outline"]["width"] == "2px"
                    )
                    assert cap_tab_check["outline"]["contrast"] >= 4.5

                    # 7c. _modules/imednet/auth/api_key.html a.viewcode-back [docs] aria-labels & 4-mode focus ring
                    link_page.goto(
                        f"http://127.0.0.1:{port}/_modules/imednet/auth/api_key.html",
                        wait_until="load",
                    )
                    link_page.add_script_tag(content=contrast_helper_js)
                    link_page.add_script_tag(content=outline_helper_js)
                    backlink_meta = link_page.evaluate(
                        """() => {
                            const backlinks = Array.from(document.querySelectorAll('a.viewcode-back'));
                            if (backlinks[0]) backlinks[0].id = 'test-viewcode-back';
                            return backlinks.map((el) => {
                                const r = el.getBoundingClientRect();
                                return {
                                    label: el.getAttribute('aria-label') || '',
                                    width: r.width,
                                    height: r.height
                                };
                            });
                        }"""
                    )
                    assert len(backlink_meta) >= 1
                    assert all(
                        item["label"].startswith("[docs] for imednet.auth.api_key.")
                        and item["width"] >= 30
                        and item["height"] >= 24.0
                        for item in backlink_meta
                    )

                    for theme in ("light", "dark"):
                        link_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                        link_page.locator("#test-viewcode-back").focus()
                        link_page.keyboard.press("Shift")
                        back_std = link_page.evaluate(
                            "window.__checkToggleOutline('#test-viewcode-back')"
                        )
                        assert back_std["matches"] is True
                        assert back_std["style"] == "solid" and back_std["width"] == "2px"
                        assert back_std["contrast"] >= 4.5

                    link_page.emulate_media(contrast="more")
                    for theme in ("light", "dark"):
                        link_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                        link_page.locator("#test-viewcode-back").focus()
                        link_page.keyboard.press("Shift")
                        back_hc = link_page.evaluate(
                            "window.__checkToggleOutline('#test-viewcode-back')"
                        )
                        assert back_hc["matches"] is True
                        assert back_hc["style"] == "solid" and back_hc["width"] == "2px"
                        assert back_hc["contrast"] >= 7.0
                    link_page.emulate_media(contrast="no-preference")

                    link_page.emulate_media(forced_colors="active")
                    fc_back_hl = link_page.evaluate(
                        """() => {
                            const p = document.createElement('span');
                            p.style.cssText = 'forced-color-adjust: none !important; outline: 2px solid Highlight !important; display: none;';
                            document.body.appendChild(p);
                            const c = getComputedStyle(p).outlineColor;
                            p.remove();
                            return c;
                        }"""
                    )
                    link_page.locator("#test-viewcode-back").focus()
                    link_page.keyboard.press("Shift")
                    back_fc = link_page.evaluate(
                        "window.__checkToggleOutline('#test-viewcode-back')"
                    )
                    assert back_fc["matches"] is True
                    assert back_fc["style"] == "solid" and back_fc["width"] == "2px"
                    assert back_fc["color"] == fc_back_hl
                    link_page.emulate_media(forced_colors="none")
                    link_page.evaluate("document.body.setAttribute('data-theme', 'light')")

                    # 7c-2. genindex.html .genindex-jumpbox a 4-mode focus ring
                    link_page.goto(
                        f"http://127.0.0.1:{port}/genindex.html",
                        wait_until="load",
                    )
                    link_page.add_script_tag(content=contrast_helper_js)
                    link_page.add_script_tag(content=outline_helper_js)
                    jumpbox_count = link_page.evaluate(
                        """() => {
                            const links = Array.from(document.querySelectorAll('.genindex-jumpbox a'));
                            if (links[0]) links[0].id = 'test-genindex-jumpbox-link';
                            return links.length;
                        }"""
                    )
                    assert jumpbox_count >= 20

                    for theme in ("light", "dark"):
                        link_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                        link_page.locator("#test-genindex-jumpbox-link").focus()
                        link_page.keyboard.press("Shift")
                        jb_std = link_page.evaluate(
                            "window.__checkToggleOutline('#test-genindex-jumpbox-link')"
                        )
                        assert jb_std["matches"] is True
                        assert jb_std["style"] == "solid" and jb_std["width"] == "2px"
                        assert jb_std["contrast"] >= 4.5

                    link_page.emulate_media(contrast="more")
                    for theme in ("light", "dark"):
                        link_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                        link_page.locator("#test-genindex-jumpbox-link").focus()
                        link_page.keyboard.press("Shift")
                        jb_hc = link_page.evaluate(
                            "window.__checkToggleOutline('#test-genindex-jumpbox-link')"
                        )
                        assert jb_hc["matches"] is True
                        assert jb_hc["style"] == "solid" and jb_hc["width"] == "2px"
                        assert jb_hc["contrast"] >= 7.0
                    link_page.emulate_media(contrast="no-preference")

                    link_page.emulate_media(forced_colors="active")
                    fc_jb_hl = link_page.evaluate(
                        """() => {
                            const p = document.createElement('span');
                            p.style.cssText = 'forced-color-adjust: none !important; outline: 2px solid Highlight !important; display: none;';
                            document.body.appendChild(p);
                            const c = getComputedStyle(p).outlineColor;
                            p.remove();
                            return c;
                        }"""
                    )
                    link_page.locator("#test-genindex-jumpbox-link").focus()
                    link_page.keyboard.press("Shift")
                    jb_fc = link_page.evaluate(
                        "window.__checkToggleOutline('#test-genindex-jumpbox-link')"
                    )
                    assert jb_fc["matches"] is True
                    assert jb_fc["style"] == "solid" and jb_fc["width"] == "2px"
                    assert jb_fc["color"] == fc_jb_hl
                    link_page.emulate_media(forced_colors="none")
                    link_page.evaluate("document.body.setAttribute('data-theme', 'light')")

                    # 7d. 24x24px SC 2.5.8 target floors, SC 1.4.10 320px reflow, & axe-core 4.14.1 target-size
                    api_rel_pages = sorted(
                        p.relative_to(html_dir).as_posix()
                        for p in (html_dir / "reference" / "api").glob("*.html")
                    )
                    core_audit_pages = [
                        "index.html",
                        "how-to/cli.html",
                        "explanation/parsing.html",
                        "explanation/schema_validation.html",
                        "reference/rest_api_reference.html",
                        "reference/VPAT.html",
                        "genindex.html",
                        "py-modindex.html",
                        "_modules/imednet/auth/api_key.html",
                        "_modules/imednet/validation/cache.html",
                        "_modules/imednet/sdk.html",
                    ]
                    target_audit_pages = list(dict.fromkeys([*core_audit_pages, *api_rel_pages]))
                    assert len(target_audit_pages) >= 54, (
                        f"Expected >= 54 pages in target-size audit corpus, got {len(target_audit_pages)}"
                    )

                    axe_sample_pages = (
                        "reference/api/imednet.auth.html",
                        "reference/api/imednet.integrations.html",
                        "reference/api/imednet.models.html",
                        "reference/api/imednet.utils.html",
                        "explanation/parsing.html",
                        "explanation/schema_validation.html",
                        "how-to/cli.html",
                        "genindex.html",
                        "_modules/imednet/auth/api_key.html",
                    )

                    for vp_w, vp_h in ((1280, 800), (320, 640)):
                        link_page.set_viewport_size({"width": vp_w, "height": vp_h})
                        audited_hl = 0
                        audited_src = 0
                        audited_back = 0
                        audited_jumpbox = 0
                        for ov_rel in target_audit_pages:
                            link_page.goto(
                                f"http://127.0.0.1:{port}/{ov_rel}",
                                wait_until="load",
                            )
                            page_audit = link_page.evaluate(
                                """() => {
                                    const undersized = [];
                                    const misaligned = [];
                                    const widthDiffViolations = [];
                                    let hlCount = 0;
                                    let srcCount = 0;
                                    let backCount = 0;
                                    let jumpboxCount = 0;

                                    for (const [sel, kind] of [
                                        ['a.headerlink', 'headerlink'],
                                        ['.viewcode-source-link', 'source'],
                                        ['a.viewcode-back', 'backlink'],
                                        ['.genindex-jumpbox a', 'genindex-jumpbox']
                                    ]) {
                                        for (const el of document.querySelectorAll(sel)) {
                                            const cs = getComputedStyle(el);
                                            if (cs.display === 'none') continue;
                                            if (kind === 'headerlink') hlCount += 1;
                                            else if (kind === 'source') srcCount += 1;
                                            else if (kind === 'backlink') backCount += 1;
                                            else jumpboxCount += 1;

                                            const r = el.getBoundingClientRect();
                                            if (r.width < 24.0 - 0.05 || r.height < 24.0 - 0.05) {
                                                undersized.push({
                                                    kind,
                                                    width: Number(r.width.toFixed(2)),
                                                    height: Number(r.height.toFixed(2)),
                                                    label: el.getAttribute('aria-label') || ''
                                                });
                                            }
                                            if (kind === 'headerlink' && el.closest('dt.sig')) {
                                                if (cs.textIndent !== '0px') {
                                                    misaligned.push({
                                                        textIndent: cs.textIndent,
                                                        label: el.getAttribute('aria-label') || ''
                                                    });
                                                } else {
                                                    const range = document.createRange();
                                                    range.selectNodeContents(el);
                                                    const gr = range.getBoundingClientRect();
                                                    if (gr.left < r.left - 0.5 || gr.right > r.right + 0.5) {
                                                        misaligned.push({
                                                            boxLeft: Number(r.left.toFixed(2)),
                                                            glyphLeft: Number(gr.left.toFixed(2)),
                                                            label: el.getAttribute('aria-label') || ''
                                                        });
                                                    }
                                                }
                                            }
                                            if (kind === 'source') {
                                                const sp = el.querySelector('.viewcode-link');
                                                if (sp) {
                                                    const diff = Math.abs(r.width - sp.getBoundingClientRect().width);
                                                    if (diff > 2.0) {
                                                        widthDiffViolations.push({
                                                            diff: Number(diff.toFixed(2)),
                                                            label: el.getAttribute('aria-label') || ''
                                                        });
                                                    }
                                                }
                                            }
                                        }
                                    }

                                    return {
                                        scrollWidth: document.documentElement.scrollWidth,
                                        innerWidth: window.innerWidth,
                                        hlCount,
                                        srcCount,
                                        backCount,
                                        jumpboxCount,
                                        undersized: undersized.slice(0, 5),
                                        misaligned: misaligned.slice(0, 5),
                                        widthDiffViolations: widthDiffViolations.slice(0, 5)
                                    };
                                }"""
                            )
                            audited_hl += page_audit["hlCount"]
                            audited_src += page_audit["srcCount"]
                            audited_back += page_audit["backCount"]
                            audited_jumpbox += page_audit["jumpboxCount"]
                            assert page_audit["scrollWidth"] <= page_audit["innerWidth"], (
                                f"Horizontal overflow on {ov_rel} at {vp_w}x{vp_h}: {page_audit}"
                            )
                            assert page_audit["undersized"] == [], (
                                f"SC 2.5.8 undersized targets on {ov_rel} at {vp_w}x{vp_h}: "
                                f"{page_audit['undersized']}"
                            )
                            assert page_audit["misaligned"] == [], (
                                f"Misaligned signature permalink glyphs on {ov_rel} at {vp_w}x{vp_h}: "
                                f"{page_audit['misaligned']}"
                            )
                            assert page_audit["widthDiffViolations"] == [], (
                                f"Outer/inner [source] width mismatch on {ov_rel} at {vp_w}x{vp_h}: "
                                f"{page_audit['widthDiffViolations']}"
                            )

                            if ov_rel in axe_sample_pages:
                                link_page.add_script_tag(content=axe_js_source)
                                # Verify focused state and hovered/revealed state with axe-core 4.14.1 target-size
                                axe_focus_check = link_page.evaluate(
                                    """async () => {
                                        const focusTarget = document.querySelector(
                                            'dt.sig > a.headerlink, h1 > a.headerlink, a.viewcode-back, .genindex-jumpbox a'
                                        );
                                        if (focusTarget) focusTarget.focus();
                                        const res = await window.axe.run(document, {
                                            rules: { 'target-size': { enabled: true } },
                                            runOnly: { type: 'rule', values: ['target-size'] }
                                        });
                                        return {
                                            version: window.axe.version,
                                            violations: res.violations.map((v) => ({
                                                id: v.id,
                                                nodes: v.nodes.slice(0, 3).map((n) => ({
                                                    target: n.target,
                                                    summary: n.failureSummary
                                                }))
                                            }))
                                        };
                                    }"""
                                )
                                assert axe_focus_check["version"] == "4.14.1"
                                assert axe_focus_check["violations"] == [], (
                                    f"axe-core target-size violations (focused) on {ov_rel} at {vp_w}x{vp_h}: "
                                    f"{axe_focus_check['violations']}"
                                )

                                link_page.add_style_tag(
                                    content="a.headerlink { opacity: 1 !important; }"
                                )
                                first_hl = link_page.locator(
                                    "a.headerlink, .viewcode-source-link, a.viewcode-back, .genindex-jumpbox a"
                                ).first
                                if first_hl.count() > 0:
                                    first_hl.hover()
                                axe_hover_violations = link_page.evaluate(
                                    """async () => {
                                        const res = await window.axe.run(document, {
                                            rules: { 'target-size': { enabled: true } },
                                            runOnly: { type: 'rule', values: ['target-size'] }
                                        });
                                        return res.violations.map((v) => ({
                                            id: v.id,
                                            nodes: v.nodes.slice(0, 3).map((n) => ({
                                                target: n.target,
                                                summary: n.failureSummary
                                            }))
                                        }));
                                    }"""
                                )
                                assert axe_hover_violations == [], (
                                    f"axe-core target-size violations (hovered/revealed) on {ov_rel} at {vp_w}x{vp_h}: "
                                    f"{axe_hover_violations}"
                                )

                        assert audited_hl >= 4000
                        assert audited_src >= 1400
                        assert audited_back >= 50
                        assert audited_jumpbox >= 20

                    # Preserve 375x667 horizontal overflow check across key pages
                    link_page.set_viewport_size({"width": 375, "height": 667})
                    for ov_rel in (
                        "reference/api/imednet.auth.html",
                        "explanation/parsing.html",
                        "explanation/schema_validation.html",
                        "_modules/imednet/auth/api_key.html",
                    ):
                        link_page.goto(
                            f"http://127.0.0.1:{port}/{ov_rel}",
                            wait_until="load",
                        )
                        ov_dims = link_page.evaluate(
                            """() => ({
                                scrollWidth: document.documentElement.scrollWidth,
                                innerWidth: window.innerWidth
                            })"""
                        )
                        assert ov_dims["scrollWidth"] <= ov_dims["innerWidth"], (
                            f"Horizontal overflow on {ov_rel} at 375x667: {ov_dims}"
                        )

                    # 7e. Page utility controls (.content-icon-container): region landmark,
                    # 24x24px target size (desktop 1280x900 & mobile 390x844), & 4-mode focus rings
                    utility_audit_pages = (
                        "index.html",
                        "how-to/cli.html",
                        "explanation/parsing.html",
                        "genindex.html",
                        "py-modindex.html",
                        "search.html",
                    )
                    for vp_w, vp_h in ((1280, 900), (390, 844)):
                        link_page.set_viewport_size({"width": vp_w, "height": vp_h})
                        audited_view = 0
                        audited_edit = 0
                        audited_theme = 0
                        for util_rel in utility_audit_pages:
                            link_page.goto(
                                f"http://127.0.0.1:{port}/{util_rel}",
                                wait_until="load",
                            )
                            link_page.add_script_tag(content=axe_js_source)
                            util_check = link_page.evaluate(
                                """async () => {
                                    const containers = Array.from(
                                        document.querySelectorAll('.content-icon-container')
                                    ).map((c) => ({
                                        role: c.getAttribute('role'),
                                        ariaLabel: c.getAttribute('aria-label')
                                    }));

                                    const isVisible = (el) => {
                                        let cur = el;
                                        while (cur && cur.nodeType === 1) {
                                            const cs = getComputedStyle(cur);
                                            if (cs.display === 'none' || cs.visibility === 'hidden') {
                                                return false;
                                            }
                                            cur = cur.parentElement;
                                        }
                                        const r = el.getBoundingClientRect();
                                        return r.width > 0 || r.height > 0;
                                    };

                                    const undersized = [];
                                    const counts = { view: 0, edit: 0, theme: 0 };
                                    for (const [sel, kind] of [
                                        ['.content-icon-container .view-this-page a', 'view'],
                                        ['.content-icon-container .edit-this-page a', 'edit'],
                                        ['.content-icon-container .theme-toggle', 'theme']
                                    ]) {
                                        for (const el of document.querySelectorAll(sel)) {
                                            if (!isVisible(el)) continue;
                                            counts[kind] += 1;
                                            const r = el.getBoundingClientRect();
                                            if (r.width < 24.0 - 0.05 || r.height < 24.0 - 0.05) {
                                                undersized.push({
                                                    kind,
                                                    width: Number(r.width.toFixed(2)),
                                                    height: Number(r.height.toFixed(2))
                                                });
                                            }
                                        }
                                    }

                                    const axeRes = await window.axe.run(document, {
                                        rules: { region: { enabled: true } },
                                        runOnly: { type: 'rule', values: ['region'] }
                                    });
                                    const utilityRegionViolations = [];
                                    for (const v of axeRes.violations) {
                                        for (const n of v.nodes) {
                                            const targets = (n.target || []).join(' ');
                                            if (
                                                targets.includes('content-icon-container') ||
                                                targets.includes('view-this-page') ||
                                                targets.includes('edit-this-page') ||
                                                targets.includes('theme-toggle') ||
                                                targets.includes('toc-content-icon')
                                            ) {
                                                utilityRegionViolations.push({
                                                    target: n.target,
                                                    summary: n.failureSummary
                                                });
                                            }
                                        }
                                    }

                                    return {
                                        containers,
                                        counts,
                                        undersized,
                                        utilityRegionViolations
                                    };
                                }"""
                            )
                            assert len(util_check["containers"]) >= 1, (
                                f"Expected .content-icon-container on {util_rel}"
                            )
                            for container_info in util_check["containers"]:
                                assert container_info == {
                                    "role": "region",
                                    "ariaLabel": "Page utilities",
                                }, (
                                    f"Unexpected .content-icon-container landmark attrs on {util_rel}: "
                                    f"{container_info}"
                                )
                            assert util_check["utilityRegionViolations"] == [], (
                                f"axe-core region violations on {util_rel} at {vp_w}x{vp_h}: "
                                f"{util_check['utilityRegionViolations']}"
                            )
                            assert util_check["undersized"] == [], (
                                f"Undersized page utility controls on {util_rel} at {vp_w}x{vp_h}: "
                                f"{util_check['undersized']}"
                            )
                            audited_view += util_check["counts"]["view"]
                            audited_edit += util_check["counts"]["edit"]
                            audited_theme += util_check["counts"]["theme"]

                        assert audited_view >= 3, (
                            f"Expected >= 3 visible View links at {vp_w}x{vp_h}, got {audited_view}"
                        )
                        assert audited_edit >= 3, (
                            f"Expected >= 3 visible Edit links at {vp_w}x{vp_h}, got {audited_edit}"
                        )
                        if vp_w >= 1280:
                            assert audited_theme >= 6, (
                                f"Expected >= 6 visible desktop theme toggles at {vp_w}x{vp_h}, "
                                f"got {audited_theme}"
                            )

                    # Verify View and Edit keyboard focus outlines across default, prefers-contrast, and forced-colors
                    link_page.set_viewport_size({"width": 1280, "height": 900})
                    link_page.goto(
                        f"http://127.0.0.1:{port}/index.html",
                        wait_until="load",
                    )
                    link_page.add_script_tag(content=contrast_helper_js)
                    link_page.add_script_tag(content=outline_helper_js)

                    utility_link_selectors = (
                        ".content-icon-container .view-this-page a",
                        ".content-icon-container .edit-this-page a",
                    )
                    for theme in ("light", "dark"):
                        link_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                        for util_sel in utility_link_selectors:
                            link_page.locator(util_sel).first.focus()
                            link_page.keyboard.press("Shift")
                            util_std = link_page.evaluate(
                                f"window.__checkToggleOutline({json.dumps(util_sel)})"
                            )
                            assert util_std["matches"] is True
                            assert util_std["style"] == "solid" and util_std["width"] == "2px"
                            assert util_std["contrast"] >= 4.5

                    link_page.emulate_media(contrast="more")
                    for theme in ("light", "dark"):
                        link_page.evaluate(f"document.body.setAttribute('data-theme', '{theme}')")
                        for util_sel in utility_link_selectors:
                            link_page.locator(util_sel).first.focus()
                            link_page.keyboard.press("Shift")
                            util_hc = link_page.evaluate(
                                f"window.__checkToggleOutline({json.dumps(util_sel)})"
                            )
                            assert util_hc["matches"] is True
                            assert util_hc["style"] == "solid" and util_hc["width"] == "2px"
                            assert util_hc["contrast"] >= 7.0
                    link_page.emulate_media(contrast="no-preference")

                    link_page.emulate_media(forced_colors="active")
                    fc_util_sys = link_page.evaluate(
                        """() => {
                            const p = document.createElement('span');
                            p.style.cssText = 'forced-color-adjust: none !important; background-color: ButtonFace !important; color: ButtonText !important; outline: 2px solid Highlight !important; display: none;';
                            document.body.appendChild(p);
                            const cs = getComputedStyle(p);
                            const out = {
                                buttonFace: cs.backgroundColor,
                                buttonText: cs.color,
                                highlight: cs.outlineColor
                            };
                            p.remove();
                            return out;
                        }"""
                    )
                    for util_sel in utility_link_selectors:
                        link_page.locator(util_sel).first.focus()
                        link_page.keyboard.press("Shift")
                        util_fc = link_page.evaluate(
                            f"window.__checkToggleOutline({json.dumps(util_sel)})"
                        )
                        assert util_fc["matches"] is True
                        assert util_fc["style"] == "solid" and util_fc["width"] == "2px"
                        assert util_fc["color"] == fc_util_sys["highlight"]
                        util_fc_base = link_page.evaluate(
                            """(sel) => {
                                const el = document.querySelector(sel);
                                const cs = getComputedStyle(el);
                                return {
                                    bg: cs.backgroundColor,
                                    color: cs.color,
                                    borderWidth: parseFloat(cs.borderTopWidth) || 0
                                };
                            }""",
                            util_sel,
                        )
                        assert util_fc_base["bg"] == fc_util_sys["buttonFace"]
                        assert util_fc_base["color"] == fc_util_sys["buttonText"]
                        assert util_fc_base["borderWidth"] >= 1.0
                    link_page.emulate_media(forced_colors="none")
                    link_page.evaluate("document.body.setAttribute('data-theme', 'light')")
                finally:
                    link_page.close()

                context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
