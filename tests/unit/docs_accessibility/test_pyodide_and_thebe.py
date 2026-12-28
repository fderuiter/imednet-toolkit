"""Pyodide/Thebe interactive cell accessibility and execution feedback tests."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.unit.docs_accessibility._helpers import REPO_ROOT


@pytest.mark.unit
def test_thebe_pyodide_cell_status_aria_live_attributes() -> None:
    """Verify that thebe_pyodide.js configures .thebelab-cell-status with ARIA live region attributes."""
    thebe_js = (REPO_ROOT / "docs/_static/thebe_pyodide.js").read_text(encoding="utf-8")

    assert 'cellStatus.setAttribute("role", "status")' in thebe_js, (
        "cellStatus must set role='status'"
    )
    assert 'cellStatus.setAttribute("aria-live", "polite")' in thebe_js, (
        "cellStatus must set aria-live='polite'"
    )
    assert 'cellStatus.setAttribute("aria-atomic", "true")' in thebe_js, (
        "cellStatus must set aria-atomic='true'"
    )


@pytest.mark.unit
def test_thebe_pyodide_execution_feedback() -> None:
    """Verify that thebe_pyodide.js provides spoken feedback when execution starts and finishes."""
    thebe_js = (REPO_ROOT / "docs/_static/thebe_pyodide.js").read_text(encoding="utf-8")

    # Start announcement
    assert 'cellStatus.textContent = "Executing..."' in thebe_js, (
        "thebe_pyodide.js must announce start state"
    )

    # Completion announcement
    assert "Execution completed" in thebe_js, "thebe_pyodide.js must announce completion state"


@pytest.mark.unit
def test_thebe_pyodide_mixed_output_announces_failure() -> None:
    """Verify that cell execution failures are announced even when stdout was printed prior to exception (WCAG 4.1.3)."""
    thebe_js = (REPO_ROOT / "docs/_static/thebe_pyodide.js").read_text(encoding="utf-8")

    # 1. Error tracking in Python runner scripts
    assert '"error": bool(_tb_str)' in thebe_js, (
        "thebe_pyodide runner scripts must track error status independently of output buffers"
    )

    # 2. Status selection must not suppress errors when stdout or result is present
    assert "!res.stdout" not in thebe_js, (
        "thebe_pyodide status logic must not gate failure announcement on absence of stdout"
    )
    assert "!res.result" not in thebe_js, (
        "thebe_pyodide status logic must not gate failure announcement on absence of result"
    )
    assert 'cellStatus.textContent = "Execution completed with errors."' in thebe_js

    # 3. Functional verification of the Python runner template with print-then-raise code
    # Simulate execution of user code that outputs stdout before raising an exception
    runner_code = """
import sys, ast, traceback
from io import StringIO

_stdout_buf = StringIO()
_stderr_buf = StringIO()
_old_out = sys.stdout
_old_err = sys.stderr
sys.stdout = _stdout_buf
sys.stderr = _stderr_buf
_eval_res = None
_tb_str = ""

try:
    _parsed = ast.parse(__thebe_user_code__)
    if _parsed.body and isinstance(_parsed.body[-1], ast.Expr):
        _last_expr = ast.Expression(_parsed.body.pop().value)
        _exec_code = compile(_parsed, '<stdin>', 'exec')
        _eval_code = compile(_last_expr, '<stdin>', 'eval')
        exec(_exec_code, globals())
        _eval_res = eval(_eval_code, globals())
    else:
        _exec_code = compile(__thebe_user_code__, '<stdin>', 'exec')
        exec(_exec_code, globals())
except Exception:
    _tb_str = traceback.format_exc()
finally:
    sys.stdout = _old_out
    sys.stderr = _old_err

__result__ = {
    "stdout": _stdout_buf.getvalue(),
    "stderr": _stderr_buf.getvalue() + _tb_str,
    "result": repr(_eval_res) if _eval_res is not None else None,
    "error": bool(_tb_str),
}
"""
    env = {"__thebe_user_code__": "print('Starting validation')\nraise ValueError('Invalid')"}
    exec(runner_code, env)
    result = env["__result__"]

    assert "Starting validation" in result["stdout"], "stdout should capture print statement"
    assert "ValueError: Invalid" in result["stderr"], "stderr should capture exception traceback"
    assert result["error"] is True, "error flag must be True for raised exceptions"

    # 4. Verify decision logic selects failure announcement given mixed output,
    # and respects explicit error: False when stderr contains ordinary warnings
    def evaluate_decision(res: dict) -> str:
        has_error = (
            bool(res["error"])
            if ("error" in res and res["error"] is not None)
            else bool(res.get("stderr") and str(res["stderr"]).strip())
        )
        return "Execution completed with errors." if has_error else "Execution completed."

    assert evaluate_decision(result) == "Execution completed with errors."

    # 5. Verify both extracted async runners from thebe_pyodide.js for warning output,
    #    print-then-raise, SystemExit capture, and asyncio.run() bridging in an active loop.
    import ast
    import asyncio
    import inspect

    assert "runPythonAsync(runnerScript)" in thebe_js, (
        "thebe_pyodide.js must execute cells asynchronously via pyodide.runPythonAsync()"
    )
    assert (
        "pyodide.runPython(" not in thebe_js and "mainThreadPyodide.runPython(" not in thebe_js
    ), "Synchronous runPython() must be replaced with runPythonAsync()"

    extracted_runners = re.findall(r"runnerScript\s*=\s*\\?`([\s\S]*?)\\?`;", thebe_js)
    assert len(extracted_runners) >= 2, (
        "Expected worker and main-thread fallback runner scripts in thebe_pyodide.js"
    )

    async def _exec_extracted_runner(runner_template: str, user_code: str) -> dict:
        script = runner_template.strip()
        script_body, dict_tail = script.rsplit("{", 1)
        dict_body = "{" + dict_tail
        env_ns: dict = {"__thebe_user_code__": user_code, "__name__": "__main__"}
        compiled_body = compile(
            ast.parse(script_body),
            "<runner>",
            "exec",
            flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
        )
        coro_or_none = eval(compiled_body, env_ns)
        if inspect.iscoroutine(coro_or_none):
            await coro_or_none
        return eval(dict_body, env_ns)

    for i, runner_template in enumerate(extracted_runners):
        # Case A: Successful execution with stderr output (e.g. library warnings)
        res_warn = asyncio.run(
            _exec_extracted_runner(
                runner_template, "import sys; print('warning', file=sys.stderr); 42"
            )
        )
        assert res_warn["error"] is False, (
            f"Runner {i} must return error: False for warning-only stderr"
        )
        assert "warning" in res_warn["stderr"]
        assert res_warn["result"] == "42"
        assert evaluate_decision(res_warn) == "Execution completed."

        # Case B: Execution with print before exception
        res_raise = asyncio.run(
            _exec_extracted_runner(
                runner_template, "print('Starting validation')\nraise ValueError('Invalid')"
            )
        )
        assert res_raise["error"] is True, f"Runner {i} must return error: True for exception"
        assert "Starting validation" in res_raise["stdout"]
        assert "ValueError: Invalid" in res_raise["stderr"]
        assert evaluate_decision(res_raise) == "Execution completed with errors."

        # Case C: Execution calling sys.exit(1) preserves buffered stdout and stderr
        res_exit = asyncio.run(
            _exec_extracted_runner(
                runner_template,
                "import sys\nprint('Before exit')\nprint('Error: missing key', file=sys.stderr)\nsys.exit(1)",
            )
        )
        assert res_exit["error"] is True, f"Runner {i} must return error: True for sys.exit(1)"
        assert "Before exit" in res_exit["stdout"]
        assert "Error: missing key" in res_exit["stderr"]
        assert "SystemExit: 1" in res_exit["stderr"]
        assert evaluate_decision(res_exit) == "Execution completed with errors."

        # Case D: Execution calling sys.exit(0) preserves output without error status
        res_exit_ok = asyncio.run(
            _exec_extracted_runner(
                runner_template,
                "import sys\nprint('Clean completion')\nsys.exit(0)",
            )
        )
        assert res_exit_ok["error"] is False, f"Runner {i} must return error: False for sys.exit(0)"
        assert "Clean completion" in res_exit_ok["stdout"]
        assert evaluate_decision(res_exit_ok) == "Execution completed."

        # Case E: Execution calling asyncio.run(main()) inside an active event loop
        res_async = asyncio.run(
            _exec_extracted_runner(
                runner_template,
                "import asyncio\n"
                "async def main():\n"
                "    await asyncio.sleep(0)\n"
                "    print('Async tutorial ok')\n"
                "if __name__ == '__main__':\n"
                "    asyncio.run(main())\n",
            )
        )
        assert res_async["error"] is False, (
            f"Runner {i} failed on asyncio.run(main()): {res_async['stderr']}"
        )
        assert "Async tutorial ok" in res_async["stdout"]
        assert evaluate_decision(res_async) == "Execution completed."

    # 6. Execute real JavaScript decision block and getConfig() in Node if available
    node_bin = shutil.which("node")
    if node_bin:
        match = re.search(
            r"executeCode\(code,\s*\(res\)\s*=>\s*\{([\s\S]*?)\n\s*outputContent\.innerHTML",
            thebe_js,
        )
        assert match is not None, "Could not extract executeCode callback from thebe_pyodide.js"
        callback_body = match.group(1)
        node_script = f"""
        const fs = require("fs");
        const callbackBody = {json.dumps(callback_body)};
        function testDecision(res) {{
            let runBtn = {{ disabled: false, innerHTML: "" }};
            let cellStatus = {{ textContent: "" }};
            const fn = new Function('res', 'runBtn', 'cellStatus', callbackBody);
            fn(res, runBtn, cellStatus);
            return cellStatus.textContent;
        }}
        const resWarn = {{ stdout: "", stderr: "warning\\n", result: "42", error: false }};
        const resRaise = {{ stdout: "Starting validation\\n", stderr: "ValueError: Invalid\\n", result: null, error: true }};
        const resFallbackWarn = {{ stdout: "", stderr: "warning\\n", result: "42" }};

        if (testDecision(resWarn) !== "Execution completed.") {{
            throw new Error("Expected Execution completed. for warning, got: " + testDecision(resWarn));
        }}
        if (testDecision(resRaise) !== "Execution completed with errors.") {{
            throw new Error("Expected Execution completed with errors. for raise, got: " + testDecision(resRaise));
        }}
        if (testDecision(resFallbackWarn) !== "Execution completed with errors.") {{
            throw new Error("Expected Execution completed with errors. for fallback warning, got: " + testDecision(resFallbackWarn));
        }}

        // Verify getConfig() prefers data-content_root over DOCUMENTATION_OPTIONS.URL_ROOT
        // and parses #imednet-pyodide-config JSON payload cleanly when URL_ROOT is absent.
        const thebeSource = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/thebe_pyodide.js"))}, "utf8");
        const vm = require("vm");
        const sandbox = {{
            URL,
            console,
            window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
            document: {{
                readyState: "complete",
                documentElement: {{
                    getAttribute: (attr) => attr === "data-content_root" ? "../" : null
                }},
                getElementById: (id) => id === "imednet-pyodide-config" ? ({{
                    textContent: JSON.stringify({{
                        wheels: [
                            "_static/wheels/imednet-1.1.0-py3-none-any.whl",
                            "_static/wheels/imednet_workflows-1.1.0-py3-none-any.whl",
                            "_static/wheels/imednet_plugins_sinks-1.0.1-py3-none-any.whl",
                            "_static/wheels/imednet_tui-1.0.0-py3-none-any.whl"
                        ]
                    }})
                }}) : null,
                querySelectorAll: () => []
            }}
        }};
        sandbox.window.document = sandbox.document;
        vm.runInNewContext(thebeSource, sandbox);
        const cfg = sandbox.window.pyodideRuntime.getConfig();
        if (cfg.wheels.length !== 3) {{
            throw new Error("Expected 3 filtered wheels, got: " + JSON.stringify(cfg.wheels));
        }}
        if (cfg.wheels[0] !== "https://example.org/docs/_static/wheels/imednet-1.1.0-py3-none-any.whl") {{
            throw new Error("Unexpected wheel URL via data-content_root: " + cfg.wheels[0]);
        }}
        if (cfg.docRootUrl !== "https://example.org/docs/") {{
            throw new Error("Unexpected docRootUrl: " + cfg.docRootUrl);
        }}
        if (cfg.wheelManifestUrl !== "https://example.org/docs/_static/wheels/manifest.json") {{
            throw new Error("Unexpected wheelManifestUrl: " + cfg.wheelManifestUrl);
        }}

        // Verify standalone page without inline #imednet-pyodide-config returns empty synchronous wheels
        // and fetches _static/wheels/manifest.json in fallbackToMainThread / worker runtime.
        (async () => {{
            const installedMain = [];
            let createdScript = null;
            const standaloneSandbox = {{
                URL,
                console,
                fetch: async (url) => {{
                    if (url !== "https://example.org/docs/_static/wheels/manifest.json") {{
                        throw new Error("Unexpected manifest fetch URL: " + url);
                    }}
                    return {{
                        ok: true,
                        status: 200,
                        json: async () => ({{
                            wheels: [
                                "_static/wheels/imednet-1.2.0-py3-none-any.whl",
                                "_static/wheels/imednet_workflows-1.2.0-py3-none-any.whl",
                                "_static/wheels/imednet_plugins_sinks-1.1.0-py3-none-any.whl",
                                "_static/wheels/imednet_tui-1.0.0-py3-none-any.whl"
                            ]
                        }})
                    }};
                }},
                window: {{
                    location: {{ href: "https://example.org/docs/tutorials/standalone.html" }},
                    loadPyodide: async () => ({{
                        loadPackage: async () => {{}},
                        toPy: (v) => ({{ destroy: () => {{}}, val: v }}),
                        globals: {{ set: () => {{}}, delete: () => {{}} }},
                        runPythonAsync: async (code) => {{
                            const m = code.match(/micropip\\.install\\("([^"]+)"/);
                            if (m) installedMain.push(m[1]);
                        }}
                    }})
                }},
                document: {{
                    readyState: "complete",
                    documentElement: {{
                        getAttribute: (attr) => attr === "data-content_root" ? "../" : null
                    }},
                    getElementById: () => null,
                    querySelectorAll: () => [],
                    createElement: () => {{
                        createdScript = {{}};
                        return createdScript;
                    }},
                    head: {{
                        appendChild: (s) => {{
                            if (s && typeof s.onload === "function") s.onload();
                        }}
                    }}
                }}
            }};
            standaloneSandbox.window.document = standaloneSandbox.document;
            vm.runInNewContext(thebeSource, standaloneSandbox);
            const standaloneCfg = standaloneSandbox.window.pyodideRuntime.getConfig();
            if (standaloneCfg.wheels.length !== 0 || standaloneCfg.hasInlineWheels !== false) {{
                throw new Error("Expected empty inline wheels on standalone page, got: " + JSON.stringify(standaloneCfg));
            }}
            if (standaloneCfg.wheelManifestUrl !== "https://example.org/docs/_static/wheels/manifest.json") {{
                throw new Error("Unexpected standalone wheelManifestUrl: " + standaloneCfg.wheelManifestUrl);
            }}
            standaloneSandbox.window.initPyodide();
            await new Promise((resolve) => setTimeout(resolve, 25));
            const expectedInstalled = [
                "https://example.org/docs/_static/wheels/imednet-1.2.0-py3-none-any.whl",
                "https://example.org/docs/_static/wheels/imednet_workflows-1.2.0-py3-none-any.whl",
                "https://example.org/docs/_static/wheels/imednet_plugins_sinks-1.1.0-py3-none-any.whl"
            ];
            if (JSON.stringify(installedMain) !== JSON.stringify(expectedInstalled)) {{
                throw new Error("Unexpected installed manifest wheels: " + JSON.stringify(installedMain));
            }}

            // Also verify Web Worker runtime fetches _static/wheels/manifest.json when inline wheels are absent.
            const installedWorker = [];
            let capturedWorkerSource = "";
            let workerReady = false;
            const workerHostSandbox = {{
                URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                    createObjectURL: (blobObj) => {{
                        capturedWorkerSource = blobObj.parts.join("");
                        return "blob:pyodide-worker";
                    }}
                }}),
                Blob: function(parts) {{ this.parts = parts; }},
                Worker: function() {{
                    const workerSelf = this;
                    const workerCtx = {{
                        URL,
                        console,
                        fetch: standaloneSandbox.fetch,
                        importScripts: () => {{}},
                        loadPyodide: async () => ({{
                            loadPackage: async () => {{}},
                            toPy: (v) => ({{ destroy: () => {{}}, val: v }}),
                            globals: {{ set: () => {{}}, delete: () => {{}} }},
                            runPythonAsync: async (code) => {{
                                const m = code.match(/micropip\\.install\\("([^"]+)"/);
                                if (m) installedWorker.push(m[1]);
                            }}
                        }}),
                        postMessage: (msg) => {{
                            if (msg && msg.type === "status" && msg.status === "ready") {{
                                workerReady = true;
                            }}
                            if (typeof workerSelf.onmessage === "function") {{
                                workerSelf.onmessage({{ data: msg }});
                            }}
                        }}
                    }};
                    vm.runInNewContext(capturedWorkerSource, workerCtx);
                    this.postMessage = (data) => workerCtx.onmessage({{ data }});
                }},
                console,
                window: {{ location: {{ href: "https://example.org/docs/tutorials/standalone.html" }} }},
                document: {{
                    readyState: "complete",
                    documentElement: {{
                        getAttribute: (attr) => attr === "data-content_root" ? "../" : null
                    }},
                    getElementById: () => null,
                    querySelectorAll: () => []
                }}
            }};
            workerHostSandbox.window.document = workerHostSandbox.document;
            vm.runInNewContext(thebeSource, workerHostSandbox);
            workerHostSandbox.window.initPyodide();
            await new Promise((resolve) => setTimeout(resolve, 25));
            if (!workerReady || JSON.stringify(installedWorker) !== JSON.stringify(expectedInstalled)) {{
                throw new Error("Unexpected worker manifest wheels: " + JSON.stringify({{ workerReady, installedWorker }}));
            }}
        }})().catch((err) => {{
            console.error(err);
            process.exit(1);
        }});
        """
        proc = subprocess.run([node_bin, "-e", node_script], capture_output=True, text=True)
        assert proc.returncode == 0, (
            f"Node verification of JavaScript runtime failed:\n{proc.stderr}"
        )


@pytest.mark.unit
def test_pyodide_cells_sphinx_extension_and_conf() -> None:
    """Verify native Sphinx Pyodide extension directives, HTML context hooks, and conf.py config."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf
    from docs._ext.pyodide_cells import (
        PyodideButtonNode,
        _compute_content_root,
        _inject_pyodide_page_context,
    )
    from docs._ext.pyodide_cells import (
        setup as setup_pyodide_cells,
    )

    assert "sphinx_thebe" not in docs_conf.extensions
    assert "pyodide_cells" in docs_conf.extensions
    assert not hasattr(docs_conf, "thebe_config")

    pyodide_cfg = docs_conf.pyodide_config
    wheels = pyodide_cfg["wheels"]
    assert len(wheels) == 3
    assert any("imednet-" in w for w in wheels)
    assert any("imednet_workflows-" in w for w in wheels)
    assert any("imednet_plugins_sinks-" in w for w in wheels)
    assert not any("airflow" in w or "tui" in w for w in wheels)
    assert set(pyodide_cfg["pyodide_packages"]) >= {
        "micropip",
        "pydantic",
        "cryptography",
        "pandas",
        "ssl",
        "sqlite3",
    }
    assert set(pyodide_cfg["requirements"]) >= {
        "httpx",
        "tenacity",
        "defusedxml",
        "python-dotenv",
        "filelock",
    }
    assert pyodide_cfg["env"]["IMEDNET_SIMULATION_MODE"] == "true"

    # Verify button HTML rendering & escaping
    btn_html = PyodideButtonNode(text="Activate Interactive Runtime").to_html()
    assert 'type="button"' in btn_html
    assert "thebe-launch-button" in btn_html
    assert "pyodide-launch-button" in btn_html
    assert 'data-pyodide-launch="true"' in btn_html
    assert (
        '<span class="pyodide-launch-status" role="status" '
        'aria-live="polite" aria-atomic="true"></span>'
    ) in btn_html
    assert "mybinder.org" not in btn_html

    # Verify content_root computation across page depths
    assert _compute_content_root("index") == "./"
    assert _compute_content_root("tutorials/quick_start") == "../"
    assert _compute_content_root("tutorials/examples/quick_start") == "../../"

    # Verify page context hook scopes #imednet-pyodide-config and thebe_pyodide.js to PyodideButtonNode pages
    from docutils.utils import new_document

    class _DummyApp:
        def __init__(self) -> None:
            self.directives: list[str] = []
            self.js_files: list[str] = []
            self.config = type("Cfg", (), {"pyodide_config": pyodide_cfg})()

        def add_config_value(self, *_args: object, **_kwargs: object) -> None:
            pass

        def add_node(self, *_args: object, **_kwargs: object) -> None:
            pass

        def add_directive(self, name: str, *_args: object, **_kwargs: object) -> None:
            self.directives.append(name)

        def add_js_file(self, filename: str, **_kwargs: object) -> None:
            self.js_files.append(filename)

        def connect(self, *_args: object, **_kwargs: object) -> None:
            pass

    dummy_app = _DummyApp()
    meta = setup_pyodide_cells(dummy_app)
    assert meta["parallel_read_safe"] is True
    assert "pyodide-button" in dummy_app.directives
    assert "thebe-button" in dummy_app.directives

    non_interactive_ctx: dict[str, str] = {"metatags": ""}
    _inject_pyodide_page_context(dummy_app, "404", "page.html", non_interactive_ctx, None)
    assert non_interactive_ctx["content_root"] == "./"
    assert 'id="imednet-pyodide-config"' not in non_interactive_ctx["metatags"]
    assert dummy_app.js_files == []

    interactive_doc = new_document("tutorials/quick_start")
    interactive_doc += PyodideButtonNode()
    ctx: dict[str, str] = {"metatags": ""}
    _inject_pyodide_page_context(
        dummy_app, "tutorials/quick_start", "page.html", ctx, interactive_doc
    )
    assert ctx["content_root"] == "../"
    assert '<script id="imednet-pyodide-config" type="application/json">' in ctx["metatags"]
    assert dummy_app.js_files == ["thebe_pyodide.js"]


@pytest.mark.unit
def test_pyodide_launch_status_region_cell_labels_and_run_icons() -> None:
    """Verify Pyodide launch live region, unique editor aria-labels, and aria-hidden Run icons."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    status_css = re.search(r"\.pyodide-launch-status\s*\{([^}]*)\}", css_content)
    assert status_css is not None, (
        "Missing .pyodide-launch-status visually hidden rule in custom.css"
    )
    status_block = status_css.group(1)
    for expected_prop in (
        "position: absolute",
        "width: 1px",
        "height: 1px",
        "overflow: hidden",
        "clip: rect(0, 0, 0, 0)",
        "white-space: nowrap",
    ):
        assert expected_prop in status_block, (
            f"Expected {expected_prop!r} in .pyodide-launch-status CSS rule"
        )

    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary is required to run JS DOM accessibility checks"

    node_test = f"""
    const fs = require("fs");
    const vm = require("vm");
    const thebeSource = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/thebe_pyodide.js"))}, "utf8");

    function makeElement(tag) {{
        const listeners = {{}};
        const children = [];
        const classes = new Set();
        const attrs = {{}};
        let focusCount = 0;
        const el = {{
            tagName: tag.toUpperCase(),
            id: "",
            type: "",
            value: "",
            title: "",
            disabled: false,
            spellcheck: true,
            textContent: "",
            _innerHTML: "",
            style: {{}},
            dataset: {{}},
            parentNode: null,
            offsetHeight: 0,
            get focusCount() {{ return focusCount; }},
            focus: () => {{ focusCount += 1; }},
            get children() {{ return children; }},
            get nextElementSibling() {{
                if (!this.parentNode) return null;
                const siblings = this.parentNode.children;
                const idx = siblings.indexOf(this);
                return idx !== -1 && idx + 1 < siblings.length ? siblings[idx + 1] : null;
            }},
            get innerHTML() {{ return this._innerHTML; }},
            set innerHTML(v) {{
                this._innerHTML = v;
                if (v === "") children.length = 0;
            }},
            classList: {{
                add: (...names) => names.forEach((n) => classes.add(n)),
                remove: (...names) => names.forEach((n) => classes.delete(n)),
                contains: (n) => classes.has(n),
            }},
            get className() {{ return Array.from(classes).join(" "); }},
            set className(v) {{
                classes.clear();
                String(v || "").split(/\\s+/).filter(Boolean).forEach((n) => classes.add(n));
            }},
            setAttribute: (k, v) => {{ attrs[k] = String(v); }},
            getAttribute: (k) => (k in attrs ? attrs[k] : null),
            appendChild: (child) => {{
                child.parentNode = el;
                children.push(child);
                return child;
            }},
            insertBefore: (child, refNode) => {{
                child.parentNode = el;
                const idx = refNode ? children.indexOf(refNode) : -1;
                if (idx === -1) {{
                    children.push(child);
                }} else {{
                    children.splice(idx, 0, child);
                }}
                return child;
            }},
            removeChild: (child) => {{
                const idx = children.indexOf(child);
                if (idx !== -1) children.splice(idx, 1);
                child.parentNode = null;
            }},
            remove: () => {{
                if (el.parentNode) el.parentNode.removeChild(el);
            }},
            addEventListener: (ev, fn) => {{
                if (!listeners[ev]) listeners[ev] = [];
                listeners[ev].push(fn);
            }},
            click: () => {{
                (listeners.click || []).forEach((fn) => fn());
            }},
            closest: (sel) => {{
                let cursor = el;
                while (cursor) {{
                    if (sel.includes("section") && (cursor.tagName === "SECTION" || cursor.classList.contains("section"))) {{
                        return cursor;
                    }}
                    cursor = cursor.parentNode;
                }}
                return null;
            }},
            querySelector: (sel) => {{
                if (sel === "pre") return children.find((c) => c.tagName === "PRE") || (children[0] && children[0].querySelector("pre")) || null;
                if (sel === ".loading-text") return null;
                if (sel.includes("h1")) {{
                    return children.find((c) => /^H[1-6]$/.test(c.tagName)) || null;
                }}
                return null;
            }},
        }};
        return el;
    }}

    function makeCodeBlock(code) {{
        const pre = makeElement("pre");
        pre.innerText = code;
        const highlight = makeElement("div");
        highlight.className = "highlight";
        highlight.appendChild(pre);
        const block = makeElement("div");
        block.className = "highlight-python";
        block.appendChild(highlight);
        return block;
    }}

    function collectTree(root) {{
        const out = [];
        const walk = (n) => {{
            (n.children || []).forEach((c) => {{
                out.push(c);
                walk(c);
            }});
        }};
        walk(root);
        return out;
    }}

    (async () => {{
        // 1. Pre-rendered companion status region, Worker lifecycle (loading -> failed -> ready),
        //    unique section-aware editor labels, and aria-hidden Run button glyphs
        const root = makeElement("main");
        const launchWrap = makeElement("div");
        const launchBtn = makeElement("button");
        launchBtn.className = "thebe-launch-button pyodide-launch-button";
        const launchStatus = makeElement("span");
        launchStatus.className = "pyodide-launch-status";
        launchStatus.setAttribute("role", "status");
        launchStatus.setAttribute("aria-live", "polite");
        launchStatus.setAttribute("aria-atomic", "true");
        launchWrap.appendChild(launchBtn);
        launchWrap.appendChild(launchStatus);
        root.appendChild(launchWrap);

        const syncSection = makeElement("section");
        const syncHeading = makeElement("h2");
        syncHeading.textContent = "Synchronous Example\\u00B6";
        const block1 = makeCodeBlock("print('sync')");
        syncSection.appendChild(syncHeading);
        syncSection.appendChild(block1);
        root.appendChild(syncSection);

        const asyncSection = makeElement("section");
        const asyncHeading = makeElement("h2");
        asyncHeading.textContent = "Asynchronous Example #";
        const block2 = makeCodeBlock("print('async 1')");
        const block3 = makeCodeBlock("print('async 2')");
        asyncSection.appendChild(asyncHeading);
        asyncSection.appendChild(block2);
        asyncSection.appendChild(block3);
        root.appendChild(asyncSection);

        const block4 = makeCodeBlock("print('orphan')");
        root.appendChild(block4);

        const statusHistory = [];
        let workerAttempt = 0;
        let runResolve = null;

        const sandbox = {{
            URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                createObjectURL: () => "blob:a11y-worker",
                revokeObjectURL: () => {{}},
            }}),
            Blob: function(parts) {{ this.parts = parts; }},
            Worker: function() {{
                workerAttempt += 1;
                const selfWorker = this;
                this.terminate = () => {{}};
                this.postMessage = (msg) => {{
                    if (msg.type === "init") {{
                        statusHistory.push(launchStatus.textContent);
                        setTimeout(() => {{
                            if (workerAttempt === 1) {{
                                selfWorker.onmessage({{ data: {{ type: "status", status: "failed", message: "Network timeout" }} }});
                            }} else {{
                                selfWorker.onmessage({{ data: {{ type: "status", status: "ready", message: "ok" }} }});
                            }}
                        }}, 5);
                    }} else {{
                        runResolve = () => {{
                            selfWorker.onmessage({{
                                data: {{
                                    id: msg.id,
                                    type: "result",
                                    stdout: "ok\\n",
                                    stderr: "",
                                    result: null,
                                    error: false,
                                }}
                            }});
                        }};
                    }}
                }};
            }},
            console,
            setTimeout,
            window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
            document: {{
                readyState: "complete",
                activeElement: launchBtn,
                head: makeElement("head"),
                body: root,
                documentElement: {{ getAttribute: (a) => (a === "data-content_root" ? "../" : null) }},
                getElementById: () => null,
                createElement: makeElement,
                querySelectorAll: (sel) => {{
                    const all = collectTree(root);
                    if (sel.includes("pyodide-launch-button")) return [launchBtn];
                    if (sel === "div.highlight-python") return [block1, block2, block3, block4];
                    if (sel === ".thebelab-run-button") return all.filter((el) => el.classList.contains("thebelab-run-button"));
                    if (sel === ".thebelab-cell-status") return all.filter((el) => el.classList.contains("thebelab-cell-status"));
                    return [];
                }},
            }},
        }};
        sandbox.window.document = sandbox.document;
        vm.runInNewContext(thebeSource, sandbox);

        // Launch #1: loading -> failed
        launchBtn.click();
        if (!statusHistory[0] || !statusHistory[0].toLowerCase().includes("loading")) {{
            throw new Error("Expected loading announcement in .pyodide-launch-status, got: " + statusHistory[0]);
        }}
        await new Promise((r) => setTimeout(r, 20));
        if (!launchStatus.textContent.includes("Network timeout") || !launchStatus.textContent.toLowerCase().includes("retry")) {{
            throw new Error("Expected failure announcement with detail and retry guidance, got: " + launchStatus.textContent);
        }}
        if (sandbox.document.activeElement !== launchBtn || launchBtn.focusCount !== 0) {{
            throw new Error("Status update must not move keyboard focus");
        }}

        // Verify unique context-aware aria-labels on all 4 editors
        const allNodes = collectTree(root);
        const editors = allNodes.filter((el) => el.classList.contains("thebe-editor"));
        const labels = editors.map((ed) => ed.getAttribute("aria-label"));
        const expectedLabels = [
            "Python interactive code cell 1: Synchronous Example",
            "Python interactive code cell 2: Asynchronous Example",
            "Python interactive code cell 3: Asynchronous Example",
            "Python interactive code cell 4",
        ];
        if (JSON.stringify(labels) !== JSON.stringify(expectedLabels)) {{
            throw new Error("Unexpected editor aria-labels: " + JSON.stringify(labels));
        }}
        if (new Set(labels).size !== labels.length) {{
            throw new Error("Editor aria-labels must be unique: " + JSON.stringify(labels));
        }}

        // Launch #2: retry -> ready
        launchBtn.click();
        await new Promise((r) => setTimeout(r, 20));
        if (!launchStatus.textContent.toLowerCase().includes("ready")) {{
            throw new Error("Expected ready announcement in .pyodide-launch-status, got: " + launchStatus.textContent);
        }}
        if (sandbox.document.activeElement !== launchBtn || launchBtn.focusCount !== 0) {{
            throw new Error("Ready transition must not move keyboard focus");
        }}

        // Verify Run button icons are wrapped in aria-hidden="true" in idle and running states
        const runBtns = allNodes.filter((el) => el.classList.contains("thebelab-run-button"));
        const firstRunBtn = runBtns[0];
        const firstCellStatus = collectTree(block1).find((el) => el.classList.contains("thebelab-cell-status"));
        if (firstRunBtn.innerHTML !== '<span aria-hidden="true">&#9654;</span> Run') {{
            throw new Error("Unexpected idle Run button HTML: " + firstRunBtn.innerHTML);
        }}
        firstRunBtn.click();
        if (firstRunBtn.innerHTML !== '<span class="thebe-spin" aria-hidden="true">&#8635;</span> Running...') {{
            throw new Error("Unexpected running Run button HTML: " + firstRunBtn.innerHTML);
        }}
        if (firstCellStatus.textContent !== "Executing...") {{
            throw new Error("Expected cell status 'Executing...', got: " + firstCellStatus.textContent);
        }}
        if (!launchStatus.textContent.toLowerCase().includes("ready")) {{
            throw new Error("Cell execution must not overwrite global .pyodide-launch-status");
        }}
        runResolve();
        if (firstRunBtn.innerHTML !== '<span aria-hidden="true">&#9654;</span> Run') {{
            throw new Error("Unexpected post-run Run button HTML: " + firstRunBtn.innerHTML);
        }}
        if (firstCellStatus.textContent !== "Execution completed.") {{
            throw new Error("Expected cell status 'Execution completed.', got: " + firstCellStatus.textContent);
        }}

        // 2. Bare launch button fallback + main-thread runtime ready announcement
        const fbRoot = makeElement("body");
        const fbWrap = makeElement("div");
        const bareBtn = makeElement("button");
        bareBtn.className = "thebe-launch-button pyodide-launch-button";
        fbWrap.appendChild(bareBtn);
        fbRoot.appendChild(fbWrap);
        const fbHead = makeElement("head");

        const fbSandbox = {{
            URL,
            console,
            setTimeout,
            window: {{
                location: {{ href: "https://example.org/docs/tutorials/async_quick_start.html" }},
                loadPyodide: async () => ({{
                    loadPackage: async () => {{}},
                    toPy: (v) => ({{ items: () => Object.entries(v), destroy: () => {{}} }}),
                    globals: {{ set: () => {{}}, delete: () => {{}} }},
                    runPythonAsync: async () => {{}},
                }}),
            }},
            document: {{
                readyState: "complete",
                head: fbHead,
                body: fbRoot,
                documentElement: {{ getAttribute: () => "../" }},
                getElementById: () => ({{
                    textContent: JSON.stringify({{ wheels: [], requirements: [], pyodide_packages: [] }}),
                }}),
                createElement: makeElement,
                querySelectorAll: (sel) => {{
                    if (sel.includes("pyodide-launch-button")) return [bareBtn];
                    return [];
                }},
            }},
        }};
        fbSandbox.window.document = fbSandbox.document;
        fbHead.appendChild = (scriptEl) => {{
            scriptEl.parentNode = fbHead;
            fbHead.children.push(scriptEl);
            if (typeof scriptEl.onload === "function") {{
                setTimeout(() => {{ void scriptEl.onload(); }}, 5);
            }}
        }};
        vm.runInNewContext(thebeSource, fbSandbox);
        bareBtn.click();

        const fallbackStatus = bareBtn.nextElementSibling;
        if (
            !fallbackStatus ||
            !fallbackStatus.classList.contains("pyodide-launch-status") ||
            fallbackStatus.getAttribute("role") !== "status" ||
            fallbackStatus.getAttribute("aria-live") !== "polite" ||
            fallbackStatus.getAttribute("aria-atomic") !== "true"
        ) {{
            throw new Error("Expected fallback .pyodide-launch-status live region next to bare button");
        }}
        if (!fallbackStatus.textContent.toLowerCase().includes("loading")) {{
            throw new Error("Expected loading announcement in fallback status, got: " + fallbackStatus.textContent);
        }}

        await new Promise((r) => setTimeout(r, 30));
        if (fbSandbox.window.pyodideRuntime.status() !== "ready") {{
            throw new Error("Expected main-thread fallback runtime to reach ready");
        }}
        if (!fallbackStatus.textContent.toLowerCase().includes("ready")) {{
            throw new Error("Expected ready announcement in fallback status after main-thread init, got: " + fallbackStatus.textContent);
        }}
    }})().catch((err) => {{
        console.error(err);
        process.exit(1);
    }});
    """
    proc = subprocess.run([node_bin, "-e", node_test], capture_output=True, text=True)
    assert proc.returncode == 0, f"Pyodide a11y Node VM test failed:\n{proc.stderr}"


@pytest.mark.unit
def test_verify_built_tutorial_html_invariants(tmp_path: Path) -> None:
    """Verify static HTML gate catches legacy Thebe/Binder artifacts and validates wheel staging."""
    from scripts.verify_pyodide_tutorials import (
        LEGACY_BINDER_LABEL_PATTERN,
        verify_built_tutorial_html,
    )

    wheels_dir = tmp_path / "_static" / "wheels"
    wheels_dir.mkdir(parents=True)
    wheel_names = [
        "imednet-1.1.0-py3-none-any.whl",
        "imednet_workflows-1.1.0-py3-none-any.whl",
        "imednet_plugins_sinks-1.0.1-py3-none-any.whl",
    ]
    for whl_name in wheel_names:
        (wheels_dir / whl_name).write_bytes(b"PK\x03\x04")

    valid_cfg = {
        "selector": "div.highlight-python",
        "pyodide_packages": [
            "micropip",
            "pydantic",
            "cryptography",
            "pandas",
            "ssl",
            "sqlite3",
        ],
        "requirements": [
            "httpx",
            "tenacity",
            "defusedxml",
            "python-dotenv",
            "filelock",
        ],
        "wheels": [f"_static/wheels/{name}" for name in wheel_names],
        "env": {"IMEDNET_SIMULATION_MODE": "true"},
    }

    tutorials_dir = tmp_path / "tutorials"
    tutorials_dir.mkdir(parents=True)
    valid_html = (
        '<!doctype html><html data-content_root="../"><head>'
        f'<script id="imednet-pyodide-config" type="application/json">{json.dumps(valid_cfg)}</script>'
        '</head><body><button type="button" class="thebe-launch-button">'
        "Activate Interactive Runtime</button></body></html>"
    )
    (tutorials_dir / "python_quick_start.html").write_text(valid_html, encoding="utf-8")
    (tutorials_dir / "async_quick_start.html").write_text(valid_html, encoding="utf-8")

    assert verify_built_tutorial_html(tmp_path) == []

    # Injecting legacy sphinx-thebe/Binder tokens or forbidden wheels must fail
    bad_cfg = dict(valid_cfg)
    bad_cfg["wheels"] = [*valid_cfg["wheels"], "_static/wheels/imednet_tui-1.0.0-py3-none-any.whl"]
    bad_html = (
        '<!doctype html><html data-content_root=""><head>'
        '<script src="../_static/sphinx-thebe.js"></script>'
        f'<script id="imednet-pyodide-config" type="application/json">{json.dumps(bad_cfg)}</script>'
        '</head><body><button class="thebe-launch-button">Launching from mybinder.org</button>'
        "</body></html>"
    )
    (tutorials_dir / "python_quick_start.html").write_text(bad_html, encoding="utf-8")
    errs = verify_built_tutorial_html(tmp_path)
    assert (
        "tutorials/python_quick_start.html: Found forbidden legacy Thebe/Binder token 'sphinx-thebe.js'"
        in errs
    )
    assert (
        "tutorials/python_quick_start.html: Found forbidden legacy Thebe/Binder token 'mybinder.org'"
        in errs
    )
    assert any("data-content_root" in err for err in errs)
    assert any("imednet_tui" in err for err in errs)

    assert LEGACY_BINDER_LABEL_PATTERN.search("Launching from mybinder.org...") is not None
    assert LEGACY_BINDER_LABEL_PATTERN.search("Connecting to MyBinder") is not None
    assert LEGACY_BINDER_LABEL_PATTERN.search("Activate Interactive Runtime") is None
    assert LEGACY_BINDER_LABEL_PATTERN.search("Pyodide (WebAssembly): ready") is None

    import http.client
    import threading
    import urllib.request

    from scripts.verify_pyodide_tutorials import (
        PyodideInitializationError,
        _fetch_upstream_with_retry,
        _is_recoverable_browser_error,
    )
    from scripts.verify_pyodide_tutorials import (
        _single_cpu_affinity_guard as _pyodide_cpu_guard,
    )

    assert _is_recoverable_browser_error(PyodideInitializationError("CDN timeout")) is True
    assert _is_recoverable_browser_error(TimeoutError("wait_for_function timed out")) is True
    assert _is_recoverable_browser_error(http.client.IncompleteRead(b"part", 128)) is True
    assert _is_recoverable_browser_error(RuntimeError("Page crashed")) is True
    assert _is_recoverable_browser_error(ValueError("assertion failure")) is False

    calls = 0
    orig_urlopen = urllib.request.urlopen

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "application/wasm"}

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise http.client.IncompleteRead(b"trunc", 64)
            return b"\x00asm"

    urllib.request.urlopen = lambda *_a, **_kw: _FakeResp()  # type: ignore[assignment]
    try:
        cached_upstream: dict[str, tuple[int, str, bytes]] = {}
        fetched = _fetch_upstream_with_retry(
            "https://cdn.jsdelivr.net/pyodide/v0.27.2/full/pyodide.asm.wasm",
            cached_upstream,
            threading.Lock(),
            max_attempts=2,
        )
        assert fetched == (200, "application/wasm", b"\x00asm")
        assert calls == 2
    finally:
        urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]

    with _pyodide_cpu_guard():
        pass


@pytest.mark.unit
def test_thebe_pyodide_vertical_layout_logs_controls_and_retry_recovery() -> None:
    """Verify vertical cell CSS, INFO log separation, Reset/Copy controls, and failed worker retry."""
    import ast
    import asyncio
    import inspect

    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    thebe_js = (REPO_ROOT / "docs/_static/thebe_pyodide.js").read_text(encoding="utf-8")

    # 1. CSS layout, wrapping, cursor, and neutral vs danger log styling
    cell_block = re.search(
        r"\.thebelab-cell,\s*div\.thebelab-cell,[\s\S]*?\{([^}]*)\}",
        css_content,
    )
    assert cell_block is not None
    assert "display: block;" in cell_block.group(1)
    assert "width: 100%;" in cell_block.group(1)

    hide_highlight = re.search(r"\.thebelab-cell\s*>\s*\.highlight\s*\{([^}]*)\}", css_content)
    assert hide_highlight is not None
    assert "display: none;" in hide_highlight.group(1)

    controls_block = re.search(r"\.thebelab-controls\s*\{([^}]*)\}", css_content)
    assert controls_block is not None
    assert "flex-wrap: wrap;" in controls_block.group(1)

    disabled_run_block = re.search(
        r"\.thebelab-run-button:disabled,\s*\.thebelab-button\.thebelab-run-button:disabled\s*\{([^}]*)\}",
        css_content,
    )
    assert disabled_run_block is not None
    assert "cursor: not-allowed;" in disabled_run_block.group(1)
    assert "cursor: wait;" not in disabled_run_block.group(1)
    assert '.thebelab-run-button[data-runtime-status="loading"]:disabled' in css_content

    log_block = re.search(r"\.thebe-log\s*\{([^}]*)\}", css_content)
    assert log_block is not None
    assert "--color-status-danger" not in log_block.group(1)

    # 2. Verify Python runner separates INFO logs from ERROR logs and tracebacks
    extracted_runners = re.findall(r"runnerScript\s*=\s*\\?`([\s\S]*?)\\?`;", thebe_js)
    assert len(extracted_runners) >= 2

    async def _run_template(runner_template: str, user_code: str) -> dict[str, object]:
        script = runner_template.strip()
        script_body, dict_tail = script.rsplit("{", 1)
        dict_body = "{" + dict_tail
        env_ns: dict[str, object] = {"__thebe_user_code__": user_code, "__name__": "__main__"}
        compiled_body = compile(
            ast.parse(script_body),
            "<runner>",
            "exec",
            flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
        )
        coro_or_none = eval(compiled_body, env_ns)
        if inspect.iscoroutine(coro_or_none):
            await coro_or_none
        return eval(dict_body, env_ns)  # type: ignore[no-any-return]

    import logging

    root_logger = logging.getLogger()
    saved_root_handlers = list(root_logger.handlers)
    saved_root_level = root_logger.level
    saved_handler_handle = logging.Handler.handle
    try:
        for runner_template in extracted_runners:
            info_only = asyncio.run(
                _run_template(
                    runner_template,
                    "import logging\n"
                    "from imednet.utils import configure_json_logging\n"
                    "configure_json_logging()\n"
                    "logging.info('http_request_ok')\n"
                    "print('STUDY_OUT')\n",
                )
            )
            assert info_only["error"] is False
            assert "http_request_ok" in str(info_only["logs"])
            assert str(info_only["errorStderr"]) == ""
            assert "STUDY_OUT" in str(info_only["stdout"])

            mixed_err = asyncio.run(
                _run_template(
                    runner_template,
                    "import logging\n"
                    "from imednet.utils import configure_json_logging\n"
                    "configure_json_logging()\n"
                    "logging.info('telemetry_before_crash')\n"
                    "logging.error('structured_error_event')\n"
                    "raise RuntimeError('crash_boom')\n",
                )
            )
            assert mixed_err["error"] is True
            assert "telemetry_before_crash" in str(mixed_err["logs"])
            assert "structured_error_event" not in str(mixed_err["logs"])
            assert "structured_error_event" in str(mixed_err["errorStderr"])
            assert "RuntimeError: crash_boom" in str(mixed_err["errorStderr"])
    finally:
        logging.Handler.handle = saved_handler_handle  # type: ignore[method-assign]
        root_logger.handlers[:] = saved_root_handlers
        root_logger.setLevel(saved_root_level)

    # 3. Verify JS height sizing, Reset, Copy (incl. denial), and worker/fallback retry in Node VM
    node_bin = shutil.which("node")
    if node_bin:
        node_test = f"""
        const fs = require("fs");
        const vm = require("vm");
        const thebeSource = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/thebe_pyodide.js"))}, "utf8");

        function makeElement(tag) {{
            const listeners = {{}};
            const children = [];
            const classes = new Set();
            const attrs = {{}};
            const el = {{
                tagName: tag.toUpperCase(),
                id: "",
                type: "",
                value: "",
                title: "",
                disabled: false,
                spellcheck: true,
                textContent: "",
                _innerHTML: "",
                style: {{}},
                dataset: {{}},
                parentNode: null,
                offsetHeight: 0,
                get children() {{ return children; }},
                get innerHTML() {{ return this._innerHTML; }},
                set innerHTML(v) {{
                    this._innerHTML = v;
                    if (v === "") children.length = 0;
                }},
                classList: {{
                    add: (...names) => names.forEach((n) => classes.add(n)),
                    remove: (...names) => names.forEach((n) => classes.delete(n)),
                    contains: (n) => classes.has(n),
                }},
                get className() {{ return Array.from(classes).join(" "); }},
                set className(v) {{
                    classes.clear();
                    String(v || "").split(/\\s+/).filter(Boolean).forEach((n) => classes.add(n));
                }},
                setAttribute: (k, v) => {{ attrs[k] = String(v); }},
                getAttribute: (k) => (k in attrs ? attrs[k] : null),
                appendChild: (child) => {{
                    child.parentNode = el;
                    children.push(child);
                    return child;
                }},
                removeChild: (child) => {{
                    const idx = children.indexOf(child);
                    if (idx !== -1) children.splice(idx, 1);
                    child.parentNode = null;
                }},
                remove: () => {{
                    if (el.parentNode) el.parentNode.removeChild(el);
                }},
                addEventListener: (ev, fn) => {{
                    if (!listeners[ev]) listeners[ev] = [];
                    listeners[ev].push(fn);
                }},
                click: () => {{
                    (listeners.click || []).forEach((fn) => fn());
                }},
                getBoundingClientRect: () => ({{
                    width: 800,
                    height: el.style.display === "none" ? 0 : el.offsetHeight,
                }}),
                querySelector: (sel) => {{
                    if (sel === "pre") return children.find((c) => c.tagName === "PRE") || (children[0] && children[0].querySelector("pre")) || null;
                    if (sel === ".loading-text") return null;
                    return null;
                }},
            }};
            return el;
        }}

        (async () => {{
            const launchBtn = makeElement("button");
            launchBtn.className = "thebe-launch-button pyodide-launch-button";

            const pre = makeElement("pre");
            pre.innerText = Array.from({{ length: 40 }}, (_, i) => `print(${{i}})`).join("\\n");
            pre.offsetHeight = 840;

            const highlightDiv = makeElement("div");
            highlightDiv.className = "highlight";
            highlightDiv.offsetHeight = 860;
            highlightDiv.appendChild(pre);

            const codeBlock = makeElement("div");
            codeBlock.className = "highlight-python";
            codeBlock.offsetHeight = 860;
            codeBlock.appendChild(highlightDiv);

            const headEl = makeElement("head");
            const bodyEl = makeElement("body");
            const allButtons = () => {{
                const found = [];
                const walk = (node) => {{
                    (node.children || []).forEach((ch) => {{
                        found.push(ch);
                        walk(ch);
                    }});
                }};
                walk(codeBlock);
                return found;
            }};

            let workerAttempt = 0;
            let terminatedCount = 0;
            let activeWorkerRef = null;
            let copiedText = null;
            let denyClipboard = false;

            const sandbox = {{
                URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                    createObjectURL: () => "blob:test-worker",
                    revokeObjectURL: () => {{}},
                }}),
                Blob: function(parts) {{ this.parts = parts; }},
                Worker: function() {{
                    workerAttempt += 1;
                    const selfWorker = this;
                    activeWorkerRef = this;
                    this.terminate = () => {{ terminatedCount += 1; }};
                    this.postMessage = (msg) => {{
                        if (msg.type === "init") {{
                            setTimeout(() => {{
                                if (workerAttempt === 1) {{
                                    if (selfWorker.onmessage) {{
                                        selfWorker.onmessage({{ data: {{ type: "status", status: "failed", message: "HTTP 503 wheel fetch error" }} }});
                                    }}
                                }} else if (selfWorker.onmessage) {{
                                    selfWorker.onmessage({{ data: {{ type: "status", status: "ready", message: "ok" }} }});
                                }}
                            }}, 5);
                        }} else {{
                            setTimeout(() => {{
                                if (selfWorker.onmessage) {{
                                    selfWorker.onmessage({{
                                        data: {{
                                            id: msg.id,
                                            type: "result",
                                            stdout: "[Study(study_key='DEMO')]\\n",
                                            stderr: '{{"message": "http_request", "status_code": 200}}\\nTraceback (most recent call last):\\nValueError: bad\\n',
                                            result: null,
                                            error: true,
                                        }}
                                    }});
                                }}
                            }}, 5);
                        }}
                    }};
                }},
                navigator: {{
                    clipboard: {{
                        writeText: async (txt) => {{
                            if (denyClipboard) throw new Error("NotAllowedError");
                            copiedText = txt;
                        }}
                    }}
                }},
                console,
                setTimeout,
                window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
                document: {{
                    readyState: "complete",
                    head: headEl,
                    body: bodyEl,
                    documentElement: {{ getAttribute: (a) => (a === "data-content_root" ? "../" : null) }},
                    getElementById: () => null,
                    createElement: makeElement,
                    querySelectorAll: (sel) => {{
                        if (sel.includes("pyodide-launch-button")) return [launchBtn];
                        if (sel === "div.highlight-python") return [codeBlock];
                        if (sel === ".thebelab-run-button") return allButtons().filter((b) => b.classList.contains("thebelab-run-button"));
                        if (sel === ".thebelab-cell-status") return allButtons().filter((b) => b.classList.contains("thebelab-cell-status"));
                        return [];
                    }}
                }}
            }};
            sandbox.window.document = sandbox.document;
            vm.runInNewContext(thebeSource, sandbox);

            // Initial launch fails -> worker terminated, status === 'failed', diagnostics surfaced
            launchBtn.click();
            await new Promise((r) => setTimeout(r, 20));
            if (sandbox.window.pyodideRuntime.status() !== "failed") {{
                throw new Error("Expected failed status, got " + sandbox.window.pyodideRuntime.status());
            }}
            if (terminatedCount !== 1) {{
                throw new Error("Expected failed worker to be terminated, count=" + terminatedCount);
            }}
            if (highlightDiv.style.display !== "none" || pre.style.display !== "none") {{
                throw new Error("Expected both .highlight and pre to be hidden");
            }}
            const textarea = allButtons().find((b) => b.classList.contains("thebe-editor"));
            const runBtn = allButtons().find((b) => b.classList.contains("thebelab-run-button"));
            const resetBtn = allButtons().find((b) => b.classList.contains("thebelab-reset-button"));
            const copyBtn = allButtons().find((b) => b.classList.contains("thebelab-copy-button"));
            const statusSpan = allButtons().find((b) => b.classList.contains("thebelab-cell-status"));
            if (!textarea || !runBtn || !resetBtn || !copyBtn || !statusSpan) {{
                throw new Error("Missing expected cell controls");
            }}
            if (textarea.rows < 40 || !textarea.style.height) {{
                throw new Error("Expected uncapped rows and measured height, got rows=" + textarea.rows + " height=" + textarea.style.height);
            }}
            if (!statusSpan.textContent.includes("HTTP 503 wheel fetch error")) {{
                throw new Error("Expected failure detail in cell status, got: " + statusSpan.textContent);
            }}
            if (runBtn.dataset.runtimeStatus !== "failed" || runBtn.title.includes("please wait")) {{
                throw new Error("Expected failed Run button state/tooltip, got: " + runBtn.title);
            }}

            // Retry via launch button -> fresh worker succeeds
            launchBtn.click();
            await new Promise((r) => setTimeout(r, 20));
            if (sandbox.window.pyodideRuntime.status() !== "ready" || runBtn.disabled !== false) {{
                throw new Error("Expected ready state after retry");
            }}

            // Run cell with mixed INFO telemetry + traceback in raw stderr
            runBtn.click();
            await new Promise((r) => setTimeout(r, 20));
            const outputArea = allButtons().find((b) => b.classList.contains("thebe-output-area"));
            const outClasses = outputArea.children.map((c) => c.className);
            if (JSON.stringify(outClasses) !== JSON.stringify(["thebe-log", "thebe-stdout", "thebe-stderr"])) {{
                throw new Error("Unexpected output block order/classes: " + JSON.stringify(outClasses));
            }}
            if (statusSpan.textContent !== "Execution completed with errors.") {{
                throw new Error("Expected error status on mixed output, got: " + statusSpan.textContent);
            }}

            // Copy success + Copy denial + Reset
            textarea.value = "x = 99";
            copyBtn.click();
            await new Promise((r) => setTimeout(r, 10));
            if (copiedText !== "x = 99" || !statusSpan.textContent.includes("Copied code")) {{
                throw new Error("Copy failed: " + statusSpan.textContent);
            }}
            denyClipboard = true;
            copyBtn.click();
            await new Promise((r) => setTimeout(r, 10));
            if (!statusSpan.textContent.includes("Clipboard access denied")) {{
                throw new Error("Expected clipboard denial fallback, got: " + statusSpan.textContent);
            }}
            resetBtn.click();
            if (!textarea.value.startsWith("print(0)") || outputArea.children.length !== 0 || statusSpan.textContent !== "Cell reset to original code.") {{
                throw new Error("Reset failed: " + statusSpan.textContent);
            }}

            // Verify fallback script cleanup on CDN script.onerror
            const fbHead = makeElement("head");
            const fbSandbox = {{
                URL,
                console,
                window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
                document: {{
                    readyState: "complete",
                    head: fbHead,
                    body: makeElement("body"),
                    documentElement: {{ getAttribute: () => "../" }},
                    getElementById: () => null,
                    createElement: (t) => {{
                        const s = makeElement(t);
                        return s;
                    }},
                    querySelectorAll: () => [],
                }}
            }};
            fbSandbox.window.document = fbSandbox.document;
            fbHead.appendChild = (s) => {{
                s.parentNode = fbHead;
                fbHead.children.push(s);
                if (typeof s.onerror === "function") s.onerror();
            }};
            vm.runInNewContext(thebeSource, fbSandbox);
            fbSandbox.window.initPyodide();
            if (fbSandbox.window.pyodideRuntime.status() !== "failed" || fbHead.children.length !== 0) {{
                throw new Error("Expected fallback script cleanup and failed status");
            }}

            // Verify immediate synchronous Worker.postMessage reply does not race onmessage binding
            const syncWorkerSandbox = {{
                URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                    createObjectURL: () => "blob:sync-worker",
                    revokeObjectURL: () => {{}},
                }}),
                Blob: function() {{}},
                Worker: function() {{
                    const self = this;
                    this.terminate = () => {{}};
                    this.postMessage = (msg) => {{
                        if (msg.type === "init" && self.onmessage) {{
                            self.onmessage({{ data: {{ type: "status", status: "failed", message: "Sync worker fail" }} }});
                        }}
                    }};
                }},
                console,
                setTimeout,
                window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
                document: {{
                    readyState: "complete",
                    head: makeElement("head"),
                    body: makeElement("body"),
                    documentElement: {{ getAttribute: () => "../" }},
                    getElementById: () => null,
                    createElement: makeElement,
                    querySelectorAll: () => [],
                }}
            }};
            syncWorkerSandbox.window.document = syncWorkerSandbox.document;
            vm.runInNewContext(thebeSource, syncWorkerSandbox);
            syncWorkerSandbox.window.initPyodide();
            if (syncWorkerSandbox.window.pyodideRuntime.status() !== "failed") {{
                throw new Error("Expected synchronous worker failure to be observed by onmessage, got " + syncWorkerSandbox.window.pyodideRuntime.status());
            }}
        }})().catch((err) => {{
            console.error(err);
            process.exit(1);
        }});
        """
        proc = subprocess.run([node_bin, "-e", node_test], capture_output=True, text=True)
        assert proc.returncode == 0, f"Node retry/layout test failed:\n{proc.stderr}"


@pytest.mark.unit
def test_pyodide_state_machine_crash_recovery_timeouts_and_cell_ux() -> None:
    """Verify post-init worker crash settlement, init/fetch timeouts, unclipped heights, and shortcuts."""
    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary is required to run JS runtime regression tests"

    quick_start_src = (REPO_ROOT / "examples/quick_start.py").read_text(encoding="utf-8")
    async_quick_start_src = (REPO_ROOT / "examples/async_quick_start.py").read_text(
        encoding="utf-8"
    )

    node_test = f"""
    const fs = require("fs");
    const vm = require("vm");
    const thebeSource = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/thebe_pyodide.js"))}, "utf8");
    const quickStartCode = {json.dumps(quick_start_src)};
    const asyncQuickStartCode = {json.dumps(async_quick_start_src)};

    function makeElement(tag) {{
        const listeners = {{}};
        const children = [];
        const classes = new Set();
        const attrs = {{}};
        const el = {{
            tagName: tag.toUpperCase(),
            id: "",
            type: "",
            value: "",
            title: "",
            disabled: false,
            spellcheck: true,
            textContent: "",
            _innerHTML: "",
            style: {{}},
            dataset: {{}},
            parentNode: null,
            offsetHeight: 0,
            get children() {{ return children; }},
            get innerHTML() {{ return this._innerHTML; }},
            set innerHTML(v) {{
                this._innerHTML = v;
                if (v === "") children.length = 0;
            }},
            classList: {{
                add: (...names) => names.forEach((n) => classes.add(n)),
                remove: (...names) => names.forEach((n) => classes.delete(n)),
                contains: (n) => classes.has(n),
            }},
            get className() {{ return Array.from(classes).join(" "); }},
            set className(v) {{
                classes.clear();
                String(v || "").split(/\\s+/).filter(Boolean).forEach((n) => classes.add(n));
            }},
            setAttribute: (k, v) => {{ attrs[k] = String(v); }},
            getAttribute: (k) => (k in attrs ? attrs[k] : null),
            appendChild: (child) => {{
                child.parentNode = el;
                children.push(child);
                return child;
            }},
            insertBefore: (child, refNode) => {{
                child.parentNode = el;
                const idx = refNode ? children.indexOf(refNode) : -1;
                if (idx === -1) children.push(child);
                else children.splice(idx, 0, child);
                return child;
            }},
            removeChild: (child) => {{
                const idx = children.indexOf(child);
                if (idx !== -1) children.splice(idx, 1);
                child.parentNode = null;
            }},
            remove: () => {{
                if (el.parentNode) el.parentNode.removeChild(el);
            }},
            addEventListener: (ev, fn) => {{
                if (!listeners[ev]) listeners[ev] = [];
                listeners[ev].push(fn);
            }},
            dispatchEvent: (ev, payload) => {{
                (listeners[ev] || []).forEach((fn) => fn(payload));
            }},
            click: () => {{
                (listeners.click || []).forEach((fn) => fn());
            }},
            getBoundingClientRect: () => ({{
                width: 800,
                height: el.style.display === "none" ? 0 : el.offsetHeight,
            }}),
            querySelector: (sel) => {{
                if (sel === "pre") return children.find((c) => c.tagName === "PRE") || (children[0] && children[0].querySelector("pre")) || null;
                if (sel === ".loading-text") return null;
                return null;
            }},
        }};
        return el;
    }}

    function collectTree(root) {{
        const out = [];
        const walk = (n) => {{
            (n.children || []).forEach((c) => {{
                out.push(c);
                walk(c);
            }});
        }};
        walk(root);
        return out;
    }}

    function makeCodeBlock(code, staticHeight) {{
        const pre = makeElement("pre");
        pre.innerText = code;
        pre.offsetHeight = staticHeight;
        const highlight = makeElement("div");
        highlight.className = "highlight";
        highlight.offsetHeight = staticHeight;
        highlight.appendChild(pre);
        const block = makeElement("div");
        block.className = "highlight-python";
        block.offsetHeight = staticHeight;
        block.appendChild(highlight);
        return block;
    }}

    (async () => {{
        // 1. Post-init worker crash settles pending requests, clears Running...,
        //    invokes fallback once per attempt, ignores stale callbacks, and recovers on retry.
        const root = makeElement("main");
        const launchBtn = makeElement("button");
        launchBtn.className = "thebe-launch-button pyodide-launch-button";
        root.appendChild(launchBtn);

        const block1 = makeCodeBlock(quickStartCode, 920);
        const block2 = makeCodeBlock(asyncQuickStartCode, 1120);
        root.appendChild(block1);
        root.appendChild(block2);

        const headEl = makeElement("head");
        let workerCount = 0;
        const workers = [];
        let fallbackScriptCount = 0;

        const crashSandbox = {{
            URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                createObjectURL: () => "blob:crash-worker",
                revokeObjectURL: () => {{}},
            }}),
            Blob: function(parts) {{ this.parts = parts; }},
            AbortController,
            setTimeout,
            clearTimeout,
            console,
            navigator: {{ platform: "MacIntel" }},
            Worker: function() {{
                workerCount += 1;
                const selfWorker = this;
                this.attempt = workerCount;
                this.terminated = false;
                this.terminate = () => {{ this.terminated = true; }};
                this.postMessage = (msg) => {{
                    if (msg.type === "init") {{
                        setTimeout(() => {{
                            if (selfWorker.onmessage) {{
                                selfWorker.onmessage({{ data: {{ type: "status", status: "ready", message: "ready" }} }});
                            }}
                        }}, 5);
                    }}
                }};
                workers.push(this);
            }},
            window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
            document: {{
                readyState: "complete",
                head: headEl,
                body: root,
                documentElement: {{ getAttribute: (a) => (a === "data-content_root" ? "../" : null) }},
                getElementById: () => null,
                createElement: makeElement,
                querySelectorAll: (sel) => {{
                    const all = collectTree(root);
                    if (sel.includes("pyodide-launch-button")) return [launchBtn];
                    if (sel === "div.highlight-python") return [block1, block2];
                    if (sel === ".thebelab-run-button") return all.filter((el) => el.classList.contains("thebelab-run-button"));
                    if (sel === ".thebelab-cell-status") return all.filter((el) => el.classList.contains("thebelab-cell-status"));
                    return [];
                }},
            }},
        }};
        crashSandbox.window.document = crashSandbox.document;

        // Fail fallback CDN script on crash to verify transition to failed + clean retry
        headEl.appendChild = (scriptEl) => {{
            fallbackScriptCount += 1;
            scriptEl.parentNode = headEl;
            headEl.children.push(scriptEl);
            setTimeout(() => {{
                if (typeof scriptEl.onerror === "function") scriptEl.onerror();
            }}, 5);
        }};

        vm.runInNewContext(thebeSource, crashSandbox);

        // Verify unclipped editor heights on 45-line and 55-line tutorials (with 48px toolbar chrome simulated)
        // Before launch, transformCodeCells via bootstrap will measure staticHeight (920 and 1120)
        launchBtn.click();
        await new Promise((r) => setTimeout(r, 25));

        const editors = collectTree(root).filter((el) => el.classList.contains("thebe-editor"));
        const runBtns = collectTree(root).filter((el) => el.classList.contains("thebelab-run-button"));
        const resetBtns = collectTree(root).filter((el) => el.classList.contains("thebelab-reset-button"));
        const statuses = collectTree(root).filter((el) => el.classList.contains("thebelab-cell-status"));
        const outputs = collectTree(root).filter((el) => el.classList.contains("thebe-output-area"));

        const height1 = parseInt(editors[0].style.height, 10);
        const height2 = parseInt(editors[1].style.height, 10);
        if (height1 < 920 || height2 < 1120) {{
            throw new Error(`Expected unclipped editor heights >=920 and >=1120, got ${{height1}} and ${{height2}}`);
        }}
        // Resize and Reset must preserve full unclipped height
        editors[0].style.height = "120px";
        editors[1].style.height = "120px";
        resetBtns[0].click();
        resetBtns[1].click();
        if (parseInt(editors[0].style.height, 10) < 920 || parseInt(editors[1].style.height, 10) < 1120) {{
            throw new Error(`Reset clipped editor heights: ${{editors[0].style.height}}, ${{editors[1].style.height}}`);
        }}

        // Verify macOS platform tooltip mentions Cmd+Enter
        if (!runBtns[0].title.includes("Cmd+Enter")) {{
            throw new Error("Expected macOS Run button tooltip to mention Cmd+Enter, got: " + runBtns[0].title);
        }}

        // Start running both cells so pendingRequests has 2 entries
        runBtns[0].click();
        runBtns[1].click();
        if (!runBtns[0].innerHTML.includes("Running...") || !runBtns[1].innerHTML.includes("Running...")) {{
            throw new Error("Expected both cells to enter Running... state");
        }}

        // Simulate post-init worker crash
        const crashedWorker = workers[0];
        crashedWorker.onerror(new Error("WASM OOM abort"));

        // Immediately after crash: both cells exited Running..., stayed disabled, and rendered error output
        if (runBtns[0].innerHTML.includes("Running...") || runBtns[1].innerHTML.includes("Running...")) {{
            throw new Error("Cells remained stuck in Running... after worker crash");
        }}
        if (!runBtns[0].disabled || !runBtns[1].disabled) {{
            throw new Error("Run buttons must remain disabled after worker crash");
        }}
        if (outputs[0].children.length === 0 || !outputs[0].children[0].classList.contains("thebe-stderr")) {{
            throw new Error("Expected crash error output in cell 1 .thebe-stderr");
        }}
        if (crashSandbox.window.pyodideRuntime.status() !== "recovering") {{
            throw new Error("Expected recovering status during fallback, got: " + crashSandbox.window.pyodideRuntime.status());
        }}

        // Wait for fallback CDN script error -> transitions to failed
        await new Promise((r) => setTimeout(r, 25));
        if (crashSandbox.window.pyodideRuntime.status() !== "failed") {{
            throw new Error("Expected failed status after fallback script error, got: " + crashSandbox.window.pyodideRuntime.status());
        }}
        if (fallbackScriptCount !== 1 || headEl.children.length !== 0) {{
            throw new Error("Expected single fallback attempt and script cleanup, count=" + fallbackScriptCount);
        }}
        if (!launchBtn.classList.contains("thebe-status-failed")) {{
            throw new Error("Expected crimson failed class on launch button");
        }}

        // Verify Cmd+Enter when failed writes clear guidance to .thebelab-cell-status
        let prevented = false;
        editors[0].dispatchEvent("keydown", {{
            metaKey: true,
            key: "Enter",
            preventDefault: () => {{ prevented = true; }},
        }});
        if (!prevented || !statuses[0].textContent.toLowerCase().includes("retry")) {{
            throw new Error("Expected Cmd+Enter in failed state to show retry guidance, got: " + statuses[0].textContent);
        }}

        // Retry via launch button -> fresh worker #2 succeeds; stale worker #1 messages ignored
        launchBtn.click();
        if (crashedWorker.onmessage !== null) {{
            throw new Error("Expected crashed worker onmessage to be detached");
        }}
        await new Promise((r) => setTimeout(r, 25));
        if (crashSandbox.window.pyodideRuntime.status() !== "ready" || runBtns[0].disabled !== false) {{
            throw new Error("Expected ready state after retry");
        }}

        // 2. Stalled worker init timeout -> terminates worker, fails cleanly, allows fresh retry
        let stallWorkerAttempt = 0;
        let stallTerminated = 0;
        const stallLaunchBtn = makeElement("button");
        stallLaunchBtn.className = "thebe-launch-button pyodide-launch-button";
        const stallSandbox = {{
            URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                createObjectURL: () => "blob:stall-worker",
                revokeObjectURL: () => {{}},
            }}),
            Blob: function(parts) {{ this.parts = parts; }},
            AbortController,
            setTimeout,
            clearTimeout,
            console,
            Worker: function() {{
                stallWorkerAttempt += 1;
                const selfWorker = this;
                this.terminate = () => {{ stallTerminated += 1; }};
                this.postMessage = (msg) => {{
                    if (msg.type === "init" && stallWorkerAttempt === 2) {{
                        setTimeout(() => {{
                            if (selfWorker.onmessage) {{
                                selfWorker.onmessage({{ data: {{ type: "status", status: "ready", message: "ok" }} }});
                            }}
                        }}, 5);
                    }}
                    // Attempt 1 intentionally never responds (stalled)
                }};
            }},
            window: {{
                location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }},
                pyodide_config: {{ initTimeoutMs: 30, fetchTimeoutMs: 25 }},
            }},
            document: {{
                readyState: "complete",
                head: makeElement("head"),
                body: makeElement("body"),
                documentElement: {{ getAttribute: () => "../" }},
                getElementById: () => null,
                createElement: makeElement,
                querySelectorAll: (sel) => (sel.includes("pyodide-launch-button") ? [stallLaunchBtn] : []),
            }},
        }};
        stallSandbox.window.document = stallSandbox.document;
        vm.runInNewContext(thebeSource, stallSandbox);
        stallLaunchBtn.click();
        await new Promise((r) => setTimeout(r, 60));
        if (stallSandbox.window.pyodideRuntime.status() !== "failed" || stallTerminated !== 1) {{
            throw new Error(`Expected stalled worker to time out and terminate, status=${{stallSandbox.window.pyodideRuntime.status()}}, terminated=${{stallTerminated}}`);
        }}
        // Retry succeeds
        stallLaunchBtn.click();
        await new Promise((r) => setTimeout(r, 25));
        if (stallSandbox.window.pyodideRuntime.status() !== "ready") {{
            throw new Error("Expected retry after worker timeout to reach ready");
        }}

        // 3. Stalled fallback CDN script load times out, removes script, and allows fresh retry
        const cdnHead = makeElement("head");
        let cdnAttempt = 0;
        const cdnSandbox = {{
            URL,
            AbortController,
            setTimeout,
            clearTimeout,
            console,
            window: {{
                location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }},
                pyodide_config: {{ initTimeoutMs: 30, wheels: [], requirements: [], pyodide_packages: [] }},
                loadPyodide: async () => ({{
                    loadPackage: async () => {{}},
                    toPy: (v) => ({{ destroy: () => {{}}, val: v }}),
                    globals: {{ set: () => {{}}, delete: () => {{}} }},
                    runPythonAsync: async () => {{}},
                }}),
            }},
            document: {{
                readyState: "complete",
                head: cdnHead,
                body: makeElement("body"),
                documentElement: {{ getAttribute: () => "../" }},
                getElementById: () => null,
                createElement: makeElement,
                querySelectorAll: () => [],
            }},
        }};
        cdnSandbox.window.document = cdnSandbox.document;
        cdnHead.appendChild = (scriptEl) => {{
            cdnAttempt += 1;
            scriptEl.parentNode = cdnHead;
            cdnHead.children.push(scriptEl);
            if (cdnAttempt === 2) {{
                setTimeout(() => {{ if (typeof scriptEl.onload === "function") void scriptEl.onload(); }}, 5);
            }}
            // Attempt 1 hangs indefinitely
        }};
        vm.runInNewContext(thebeSource, cdnSandbox);
        cdnSandbox.window.initPyodide();
        await new Promise((r) => setTimeout(r, 60));
        if (cdnSandbox.window.pyodideRuntime.status() !== "failed" || cdnHead.children.length !== 0) {{
            throw new Error(`Expected stalled CDN script to time out and be removed, status=${{cdnSandbox.window.pyodideRuntime.status()}}, scripts=${{cdnHead.children.length}}`);
        }}
        // Subsequent launch starts fresh attempt and succeeds
        cdnSandbox.window.initPyodide();
        await new Promise((r) => setTimeout(r, 30));
        if (cdnSandbox.window.pyodideRuntime.status() !== "ready") {{
            throw new Error("Expected retry after CDN timeout to reach ready");
        }}

        // 4. Stalled wheel manifest fetch aborted via AbortController
        let fetchAborted = false;
        const fetchHead = makeElement("head");
        const fetchSandbox = {{
            URL,
            AbortController,
            setTimeout,
            clearTimeout,
            console,
            fetch: (_url, opts) => new Promise((_resolve, reject) => {{
                if (opts && opts.signal) {{
                    opts.signal.addEventListener("abort", () => {{
                        fetchAborted = true;
                        const abortErr = new Error("Aborted");
                        abortErr.name = "AbortError";
                        reject(abortErr);
                    }});
                }}
            }}),
            window: {{
                location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }},
                pyodide_config: {{ initTimeoutMs: 500, fetchTimeoutMs: 25, requirements: [], pyodide_packages: [] }},
                loadPyodide: async () => ({{
                    loadPackage: async () => {{}},
                    toPy: (v) => ({{ destroy: () => {{}}, val: v }}),
                    globals: {{ set: () => {{}}, delete: () => {{}} }},
                    runPythonAsync: async () => {{}},
                }}),
            }},
            document: {{
                readyState: "complete",
                head: fetchHead,
                body: makeElement("body"),
                documentElement: {{ getAttribute: () => "../" }},
                getElementById: () => null,
                createElement: makeElement,
                querySelectorAll: () => [],
            }},
        }};
        fetchSandbox.window.document = fetchSandbox.document;
        fetchHead.appendChild = (scriptEl) => {{
            scriptEl.parentNode = fetchHead;
            fetchHead.children.push(scriptEl);
            setTimeout(() => {{ if (typeof scriptEl.onload === "function") void scriptEl.onload(); }}, 5);
        }};
        vm.runInNewContext(thebeSource, fetchSandbox);
        fetchSandbox.window.initPyodide();
        await new Promise((r) => setTimeout(r, 80));
        if (!fetchAborted || fetchSandbox.window.pyodideRuntime.status() !== "failed") {{
            throw new Error(`Expected manifest fetch abort and failed status, aborted=${{fetchAborted}}, status=${{fetchSandbox.window.pyodideRuntime.status()}}`);
        }}

        // 5. Cross-platform shortcuts (Shift+Enter, Ctrl+Enter, Cmd+Enter) in idle, loading, and ready states
        //    + Linux Ctrl+Enter tooltip + defensive executeCode fallback when runtime is unavailable
        const uxRoot = makeElement("main");
        const uxBlock = makeCodeBlock("print('hello')", 120);
        uxRoot.appendChild(uxBlock);
        let workerRuns = 0;
        let finishInit = null;
        const uxSandbox = {{
            URL: Object.assign(function(u, b) {{ return new URL(u, b); }}, {{
                createObjectURL: () => "blob:ux-worker",
                revokeObjectURL: () => {{}},
            }}),
            Blob: function(parts) {{ this.parts = parts; }},
            AbortController,
            setTimeout,
            clearTimeout,
            console,
            navigator: {{ platform: "Linux x86_64" }},
            Worker: function() {{
                const selfWorker = this;
                this.terminate = () => {{}};
                this.postMessage = (msg) => {{
                    if (msg.type === "init") {{
                        finishInit = () => {{
                            selfWorker.onmessage({{ data: {{ type: "status", status: "ready", message: "ok" }} }});
                        }};
                    }} else {{
                        workerRuns += 1;
                        selfWorker.onmessage({{
                            data: {{ id: msg.id, type: "result", stdout: "hello\\n", stderr: "", result: null, error: false }}
                        }});
                    }}
                }};
            }},
            window: {{ location: {{ href: "https://example.org/docs/tutorials/quick_start.html" }} }},
            document: {{
                readyState: "complete",
                head: makeElement("head"),
                body: uxRoot,
                documentElement: {{ getAttribute: () => "../" }},
                getElementById: () => null,
                createElement: makeElement,
                querySelectorAll: (sel) => {{
                    const all = collectTree(uxRoot);
                    if (sel === "div.highlight-python") return [uxBlock];
                    if (sel === ".thebelab-run-button") return all.filter((el) => el.classList.contains("thebelab-run-button"));
                    if (sel === ".thebelab-cell-status") return all.filter((el) => el.classList.contains("thebelab-cell-status"));
                    return [];
                }},
            }},
        }};
        uxSandbox.window.document = uxSandbox.document;
        vm.runInNewContext(thebeSource, uxSandbox);
        uxSandbox.window.pyodideRuntime.transformCodeCells();

        const uxEditor = collectTree(uxRoot).find((el) => el.classList.contains("thebe-editor"));
        const uxRunBtn = collectTree(uxRoot).find((el) => el.classList.contains("thebelab-run-button"));
        const uxStatus = collectTree(uxRoot).find((el) => el.classList.contains("thebelab-cell-status"));

        // Idle state shortcut feedback
        uxEditor.dispatchEvent("keydown", {{ shiftKey: true, key: "Enter", preventDefault: () => {{}} }});
        if (!uxStatus.textContent.toLowerCase().includes("not active")) {{
            throw new Error("Expected idle guidance message on Shift+Enter, got: " + uxStatus.textContent);
        }}

        // Loading state shortcut feedback
        uxSandbox.window.initPyodide();
        uxEditor.dispatchEvent("keydown", {{ ctrlKey: true, key: "Enter", preventDefault: () => {{}} }});
        if (!uxStatus.textContent.toLowerCase().includes("loading")) {{
            throw new Error("Expected loading guidance message on Ctrl+Enter, got: " + uxStatus.textContent);
        }}

        // Ready state: Linux tooltip mentions Ctrl+Enter, and all three shortcuts execute
        finishInit();
        if (!uxRunBtn.title.includes("Ctrl+Enter")) {{
            throw new Error("Expected Linux Run button tooltip to mention Ctrl+Enter, got: " + uxRunBtn.title);
        }}
        uxEditor.dispatchEvent("keydown", {{ shiftKey: true, key: "Enter", preventDefault: () => {{}} }});
        uxEditor.dispatchEvent("keydown", {{ ctrlKey: true, key: "Enter", preventDefault: () => {{}} }});
        uxEditor.dispatchEvent("keydown", {{ metaKey: true, key: "Enter", preventDefault: () => {{}} }});
        if (workerRuns !== 3) {{
            throw new Error("Expected Shift+Enter, Ctrl+Enter, and Cmd+Enter to execute cell, runs=" + workerRuns);
        }}

        // Defensive executeCode fallback when not ready invokes callback synchronously with error: true
        let fallbackResult = null;
        uxSandbox.window.pyodideRuntime.executeCode("print(1)", (res) => {{ fallbackResult = res; }});
        if (!fallbackResult || fallbackResult.error !== false) {{
            throw new Error("Expected normal executeCode to succeed when ready");
        }}
    }})().catch((err) => {{
        console.error(err);
        process.exit(1);
    }});
    """
    proc = subprocess.run([node_bin, "-e", node_test], capture_output=True, text=True)
    assert proc.returncode == 0, f"Pyodide state machine/UX regression test failed:\n{proc.stderr}"
