/**
 * Native Sphinx Pyodide client runtime.
 * Provides on-demand client-side WebAssembly execution for Python code blocks.
 */
(function () {
  "use strict";

  const PYODIDE_CDN_URL = "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/pyodide.js";
  const DEFAULT_INIT_TIMEOUT_MS = 60000;
  const DEFAULT_FETCH_TIMEOUT_MS = 15000;
  const RUNTIME_STATES = Object.freeze({
    IDLE: "idle",
    LOADING: "loading",
    RECOVERING: "recovering",
    READY: "ready",
    FAILED: "failed",
  });

  const EXCLUDED_WHEEL_PREFIXES = [
    "apache_airflow_providers_imednet-",
    "apache-airflow-providers-imednet-",
    "imednet_tui-",
    "imednet-tui-",
    "imednet_workspace-",
    "imednet-workspace-",
  ];

  // Event handlers for runtime status notifications
  const listeners = {};
  function on(evt, fn) {
    if (!listeners[evt]) listeners[evt] = [];
    listeners[evt].push(fn);
  }
  function trigger(evt, data) {
    const handlers = listeners[evt] || [];
    handlers.forEach((fn) => {
      try {
        fn(evt, data);
      } catch (e) {
        console.error("[pyodide-cells] Event handler error:", e);
      }
    });
  }

  let pyodideWorker = null;
  let activeWorkerUrl = null;
  let runtimeState = RUNTIME_STATES.IDLE;
  let runtimeAttemptId = 0;
  let fallbackAttemptedForId = 0;
  let activeInitTimer = null;
  let activeFallbackScript = null;
  let activeFetchAbortController = null;
  let pyodideFailureMessage = "";
  let mainThreadPyodide = null;
  let mainExecQueue = Promise.resolve();
  let executionId = 0;
  const pendingRequests = new Map();
  const installedMainWheels = new Set();

  function isRuntimeReady() {
    return runtimeState === RUNTIME_STATES.READY;
  }

  function isRuntimeBusy() {
    return (
      runtimeState === RUNTIME_STATES.LOADING ||
      runtimeState === RUNTIME_STATES.RECOVERING
    );
  }

  function isRuntimeFailed() {
    return runtimeState === RUNTIME_STATES.FAILED;
  }

  function isMacPlatform() {
    if (typeof navigator === "undefined") return false;
    const platform =
      (navigator.userAgentData && navigator.userAgentData.platform) ||
      navigator.platform ||
      navigator.userAgent ||
      "";
    return /mac|iphone|ipad|ipod/i.test(String(platform));
  }

  function getRunShortcutLabel() {
    return isMacPlatform()
      ? "Shift+Enter or Cmd+Enter"
      : "Shift+Enter or Ctrl+Enter";
  }

  function parsePositiveTimeoutMs(rawValue, fallbackMs) {
    const parsed = Number(rawValue);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : fallbackMs;
  }

  function isAllowedBrowserWheel(wheelPath) {
    const filename = String(wheelPath || "").split("/").pop() || "";
    return !EXCLUDED_WHEEL_PREFIXES.some((prefix) => filename.startsWith(prefix));
  }

  function normalizeRootPrefix(prefix) {
    if (!prefix) return "";
    return prefix.endsWith("/") ? prefix : `${prefix}/`;
  }

  function resolveWheelUrl(w, docRootUrl, wheelManifestUrl) {
    try {
      const str = String(w || "");
      if (str.startsWith("http://") || str.startsWith("https://") || str.startsWith("/")) {
        return new URL(str, docRootUrl).href;
      }
      const cleanedRel = str.startsWith("./") ? str.slice(2) : str;
      if (!cleanedRel.includes("/") && wheelManifestUrl) {
        return new URL(cleanedRel, wheelManifestUrl).href;
      }
      return new URL(cleanedRel, docRootUrl).href;
    } catch (e) {
      return w;
    }
  }

  async function fetchManifestWheels(config, externalSignal) {
    const manifestUrl = config && config.wheelManifestUrl;
    if (!manifestUrl || typeof fetch !== "function") return [];
    const timeoutMs = parsePositiveTimeoutMs(
      config && config.fetchTimeoutMs,
      DEFAULT_FETCH_TIMEOUT_MS
    );

    const hasAbortController = typeof AbortController === "function";
    const controller = hasAbortController ? new AbortController() : null;
    let timedOut = false;
    let fetchTimer = null;
    let onExternalAbort = null;

    if (controller && externalSignal) {
      if (externalSignal.aborted) {
        controller.abort();
      } else if (typeof externalSignal.addEventListener === "function") {
        onExternalAbort = () => controller.abort();
        externalSignal.addEventListener("abort", onExternalAbort, { once: true });
      }
    }

    const hasTimers =
      typeof setTimeout === "function" && typeof clearTimeout === "function";

    if (controller && hasTimers) {
      fetchTimer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
    }

    let response;
    try {
      const fetchPromise = controller
        ? fetch(manifestUrl, { signal: controller.signal })
        : fetch(manifestUrl);
      if (!controller && hasTimers) {
        response = await Promise.race([
          fetchPromise,
          new Promise((_, reject) => {
            fetchTimer = setTimeout(() => {
              timedOut = true;
              reject(
                new Error(
                  `Timed out fetching wheel manifest ${manifestUrl} after ${timeoutMs}ms`
                )
              );
            }, timeoutMs);
          }),
        ]);
      } else {
        response = await fetchPromise;
      }
    } catch (err) {
      if (timedOut) {
        throw new Error(
          `Timed out fetching wheel manifest ${manifestUrl} after ${timeoutMs}ms`
        );
      }
      if (err && err.name === "AbortError") {
        throw new Error(`Wheel manifest fetch aborted for ${manifestUrl}`);
      }
      throw err;
    } finally {
      if (fetchTimer !== null && typeof clearTimeout === "function") {
        clearTimeout(fetchTimer);
      }
      if (
        externalSignal &&
        onExternalAbort &&
        typeof externalSignal.removeEventListener === "function"
      ) {
        externalSignal.removeEventListener("abort", onExternalAbort);
      }
    }

    if (!response.ok) {
      throw new Error(
        `Failed to fetch wheel manifest ${manifestUrl}: HTTP ${response.status}`
      );
    }
    const payload = await response.json();
    const entries = Array.isArray(payload)
      ? payload
      : (payload && (payload.wheels || payload.wheel_paths)) || [];
    const baseRootUrl = (config && config.docRootUrl) || manifestUrl;
    return entries
      .filter(isAllowedBrowserWheel)
      .map((entry) => resolveWheelUrl(entry, baseRootUrl, manifestUrl));
  }

  function getConfig() {
    const defaultPyodidePackages = [
      "micropip",
      "pydantic",
      "cryptography",
      "pandas",
      "ssl",
      "sqlite3",
    ];
    const defaultRequirements = [
      "httpx",
      "tenacity",
      "defusedxml",
      "python-dotenv",
      "filelock",
      "python-json-logger",
    ];
    const defaultEnv = {
      IMEDNET_SIMULATION_MODE: "true",
      IMEDNET_API_KEY: "dummy_api_key", // pragma: allowlist secret
      IMEDNET_SECURITY_KEY: "dummy_security_key", // pragma: allowlist secret
      SNOWFLAKE_PASSWORD: "dummy_password", // pragma: allowlist secret
      IMEDNET_STUDY_KEY: "STUDY",
    };

    let rawConfig = null;
    if (typeof document !== "undefined") {
      const jsonConfigScript = document.getElementById("imednet-pyodide-config");
      if (jsonConfigScript && jsonConfigScript.textContent) {
        try {
          rawConfig = JSON.parse(jsonConfigScript.textContent);
        } catch (e) {
          console.warn("[pyodide-cells] Failed to parse #imednet-pyodide-config:", e);
        }
      }
    }

    if (
      !rawConfig &&
      typeof window !== "undefined" &&
      window.pyodide_config &&
      typeof window.pyodide_config === "object"
    ) {
      rawConfig = window.pyodide_config;
    } else if (
      !rawConfig &&
      typeof window !== "undefined" &&
      window.thebe_config &&
      typeof window.thebe_config === "object" &&
      !(typeof Element !== "undefined" && window.thebe_config instanceof Element)
    ) {
      rawConfig = window.thebe_config;
    }

    const hasInlineWheels = Boolean(
      rawConfig && (Array.isArray(rawConfig.wheels) || Array.isArray(rawConfig.wheel_paths))
    );
    const rawWheels = hasInlineWheels
      ? rawConfig.wheels || rawConfig.wheel_paths
      : [];
    const wheels = rawWheels.filter(isAllowedBrowserWheel);
    const pyodidePackages =
      (rawConfig && rawConfig.pyodide_packages) || defaultPyodidePackages;
    const requirements =
      (rawConfig && (rawConfig.requirements || rawConfig.micropip_requirements)) ||
      defaultRequirements;
    const env = Object.assign({}, defaultEnv, (rawConfig && rawConfig.env) || {});
    const selector = (rawConfig && rawConfig.selector) || "div.highlight-python";

    let docRoot = "";
    const htmlEl = typeof document !== "undefined" ? document.documentElement : null;
    const contentRootAttr =
      htmlEl && typeof htmlEl.getAttribute === "function"
        ? htmlEl.getAttribute("data-content_root")
        : null;

    if (contentRootAttr !== null && contentRootAttr !== "") {
      docRoot = normalizeRootPrefix(contentRootAttr);
    } else if (
      typeof DOCUMENTATION_OPTIONS !== "undefined" &&
      DOCUMENTATION_OPTIONS &&
      DOCUMENTATION_OPTIONS.URL_ROOT
    ) {
      docRoot = normalizeRootPrefix(String(DOCUMENTATION_OPTIONS.URL_ROOT));
    }

    const baseHref =
      typeof window !== "undefined" && window.location && window.location.href
        ? window.location.href
        : "http://localhost/";

    const docRootUrl = new URL(docRoot || "./", baseHref).href;
    const rawManifestUrl =
      rawConfig && (rawConfig.wheelManifestUrl || rawConfig.wheel_manifest_url);
    const wheelManifestUrl = rawManifestUrl
      ? new URL(String(rawManifestUrl), docRootUrl).href
      : new URL("_static/wheels/manifest.json", docRootUrl).href;

    const initTimeoutMs = parsePositiveTimeoutMs(
      rawConfig && (rawConfig.initTimeoutMs ?? rawConfig.init_timeout_ms),
      DEFAULT_INIT_TIMEOUT_MS
    );
    const fetchTimeoutMs = parsePositiveTimeoutMs(
      rawConfig && (rawConfig.fetchTimeoutMs ?? rawConfig.fetch_timeout_ms),
      DEFAULT_FETCH_TIMEOUT_MS
    );

    const resolvedWheels = wheels.map((w) => resolveWheelUrl(w, docRootUrl));

    return {
      selector: selector,
      wheels: resolvedWheels,
      hasInlineWheels: hasInlineWheels,
      docRootUrl: docRootUrl,
      wheelManifestUrl: wheelManifestUrl,
      pyodidePackages: pyodidePackages,
      requirements: requirements,
      env: env,
      initTimeoutMs: initTimeoutMs,
      fetchTimeoutMs: fetchTimeoutMs,
    };
  }

  function getRunButtonStatus() {
    if (isRuntimeReady()) return "ready";
    if (isRuntimeBusy()) return "loading";
    if (isRuntimeFailed()) return "failed";
    return "idle";
  }

  function getRunButtonTooltip() {
    if (isRuntimeReady()) return `Execute cell (${getRunShortcutLabel()})`;
    if (runtimeState === RUNTIME_STATES.RECOVERING) {
      return "Runtime recovering in main-thread mode, please wait...";
    }
    if (runtimeState === RUNTIME_STATES.LOADING) {
      return "Runtime initializing, please wait...";
    }
    if (isRuntimeFailed()) {
      return "Runtime initialization failed — click the Pyodide button to retry";
    }
    return "Activate Interactive Runtime above to execute cell";
  }

  function getNotReadyStatusMessage() {
    if (isRuntimeFailed()) {
      return pyodideFailureMessage
        ? `Runtime failed (${pyodideFailureMessage}). Click the Pyodide button above to retry.`
        : "Runtime failed. Click the Pyodide button above to retry.";
    }
    if (runtimeState === RUNTIME_STATES.RECOVERING) {
      return "Runtime is recovering in main-thread mode. Please wait before running this cell.";
    }
    if (runtimeState === RUNTIME_STATES.LOADING) {
      return "Runtime is still loading. Please wait before running this cell.";
    }
    return "Runtime is not active yet. Click 'Activate Interactive Runtime' above to run this cell.";
  }

  function setCellRunButtonsDisabled(disabled) {
    if (typeof document === "undefined") return;
    const runtimeStatus = disabled ? getRunButtonStatus() : "ready";
    const tooltip = disabled
      ? getRunButtonTooltip()
      : `Execute cell (${getRunShortcutLabel()})`;
    document.querySelectorAll(".thebelab-run-button").forEach((btn) => {
      btn.disabled = disabled;
      if (btn.dataset) {
        btn.dataset.runtimeStatus = runtimeStatus;
      } else if (typeof btn.setAttribute === "function") {
        btn.setAttribute("data-runtime-status", runtimeStatus);
      }
      btn.title = tooltip;
    });
  }

  function classifyRawStderr(rawStderr) {
    const text = String(rawStderr || "");
    if (!text.trim()) {
      return { logs: "", errorStderr: "" };
    }

    let streamPart = text;
    let tbPart = "";
    const tbIdx = text.indexOf("Traceback (most recent call last):");
    if (tbIdx !== -1) {
      streamPart = text.slice(0, tbIdx);
      tbPart = text.slice(tbIdx);
    }

    const logLines = [];
    const errLines = [];
    const lines = streamPart.split("\n");
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) {
        if (i < lines.length - 1) {
          if (errLines.length > 0 && logLines.length === 0) {
            errLines.push(line);
          } else if (logLines.length > 0 && errLines.length === 0) {
            logLines.push(line);
          }
        }
        continue;
      }

      let isNeutralLog = false;
      if (trimmed.startsWith("{") && trimmed.endsWith("}")) {
        try {
          const parsed = JSON.parse(trimmed);
          if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            const rawLevel = String(
              parsed.levelname || parsed.level || parsed.severity || ""
            ).toUpperCase();
            const isErrorLevel =
              rawLevel === "ERROR" ||
              rawLevel === "CRITICAL" ||
              rawLevel === "FATAL" ||
              rawLevel === "EXCEPTION";
            const hasExceptionField = Boolean(
              parsed.exc_info || parsed.traceback || parsed.exception
            );
            const msg = typeof parsed.message === "string" ? parsed.message.trim() : "";
            const isErrorMessage = /^(?:error|critical|fatal|traceback|systemexit)\b/i.test(msg);
            if (!isErrorLevel && !hasExceptionField && !isErrorMessage) {
              isNeutralLog =
                "message" in parsed ||
                "event" in parsed ||
                rawLevel === "INFO" ||
                rawLevel === "DEBUG" ||
                rawLevel === "WARNING" ||
                rawLevel === "WARN";
            }
          }
        } catch (_parseErr) {
          isNeutralLog = false;
        }
      } else if (/^(?:INFO|DEBUG):[A-Za-z0-9_.-]+:/.test(trimmed)) {
        isNeutralLog = true;
      }

      if (isNeutralLog) {
        logLines.push(line);
      } else {
        errLines.push(line);
      }
    }

    const logs = logLines.length > 0 ? `${logLines.join("\n")}\n` : "";
    const errPrefix = errLines.length > 0 ? `${errLines.join("\n")}\n` : "";
    return {
      logs: logs,
      errorStderr: `${errPrefix}${tbPart}`,
    };
  }

  function splitStderrOutput(res) {
    if (
      res &&
      (typeof res.logs === "string" || typeof res.errorStderr === "string")
    ) {
      return {
        logs: String(res.logs || ""),
        errorStderr: String(res.errorStderr || ""),
      };
    }
    return classifyRawStderr(res && res.stderr);
  }

  // Web Worker script running in background thread to avoid UI freeze
  const workerCode = `
    let pyodide = null;
    let ready = false;
    let initPromise = null;
    let execQueue = Promise.resolve();
    const installedWheels = new Set();
    const EXCLUDED_WHEEL_PREFIXES = ${JSON.stringify(EXCLUDED_WHEEL_PREFIXES)};

    function isAllowedBrowserWheel(wheelPath) {
      const filename = String(wheelPath || "").split("/").pop() || "";
      return !EXCLUDED_WHEEL_PREFIXES.some((prefix) => filename.startsWith(prefix));
    }

    function resolveWheelUrl(w, docRootUrl, wheelManifestUrl) {
      try {
        const str = String(w || "");
        if (str.startsWith("http://") || str.startsWith("https://") || str.startsWith("/")) {
          return new URL(str, docRootUrl).href;
        }
        const cleanedRel = str.startsWith("./") ? str.slice(2) : str;
        if (!cleanedRel.includes("/") && wheelManifestUrl) {
          return new URL(cleanedRel, wheelManifestUrl).href;
        }
        return new URL(cleanedRel, docRootUrl).href;
      } catch (e) {
        return w;
      }
    }

    async function fetchManifestWheels(config) {
      const manifestUrl = config && config.wheelManifestUrl;
      if (!manifestUrl || typeof fetch !== "function") return [];
      const rawTimeout = Number(config && config.fetchTimeoutMs);
      const timeoutMs = Number.isFinite(rawTimeout) && rawTimeout > 0 ? rawTimeout : ${DEFAULT_FETCH_TIMEOUT_MS};
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      let timedOut = false;
      let fetchTimer = null;
      const hasTimers =
        typeof setTimeout === "function" && typeof clearTimeout === "function";
      if (controller && hasTimers) {
        fetchTimer = setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs);
      }
      let response;
      try {
        const fetchPromise = controller
          ? fetch(manifestUrl, { signal: controller.signal })
          : fetch(manifestUrl);
        if (!controller && hasTimers) {
          response = await Promise.race([
            fetchPromise,
            new Promise((_, reject) => {
              fetchTimer = setTimeout(() => {
                timedOut = true;
                reject(
                  new Error(
                    "Timed out fetching wheel manifest " + manifestUrl + " after " + timeoutMs + "ms"
                  )
                );
              }, timeoutMs);
            }),
          ]);
        } else {
          response = await fetchPromise;
        }
      } catch (err) {
        if (timedOut) {
          throw new Error(
            "Timed out fetching wheel manifest " + manifestUrl + " after " + timeoutMs + "ms"
          );
        }
        if (err && err.name === "AbortError") {
          throw new Error("Wheel manifest fetch aborted for " + manifestUrl);
        }
        throw err;
      } finally {
        if (fetchTimer !== null && typeof clearTimeout === "function") {
          clearTimeout(fetchTimer);
        }
      }
      if (!response.ok) {
        throw new Error(
          "Failed to fetch wheel manifest " + manifestUrl + ": HTTP " + response.status
        );
      }
      const payload = await response.json();
      const entries = Array.isArray(payload)
        ? payload
        : (payload && (payload.wheels || payload.wheel_paths)) || [];
      const baseRootUrl = (config && config.docRootUrl) || manifestUrl;
      return entries
        .filter(isAllowedBrowserWheel)
        .map((entry) => resolveWheelUrl(entry, baseRootUrl, manifestUrl));
    }

    async function initRuntime(config) {
      if (ready) return;
      importScripts("${PYODIDE_CDN_URL}");
      pyodide = await loadPyodide();

      const pyodidePackages = (config && config.pyodidePackages) || [
        "micropip",
        "pydantic",
        "cryptography",
        "pandas",
        "ssl",
        "sqlite3"
      ];
      await pyodide.loadPackage(pyodidePackages);

      const envVars = (config && config.env) || {};
      const envProxy = pyodide.toPy(envVars);
      pyodide.globals.set("__pyodide_init_env__", envProxy);
      await pyodide.runPythonAsync(\`
import os
for _env_k, _env_v in __pyodide_init_env__.items():
    os.environ[str(_env_k)] = str(_env_v)
del __pyodide_init_env__
\`);
      envProxy.destroy();

      let wheels = Array.isArray(config && config.wheels)
        ? config.wheels.filter(isAllowedBrowserWheel)
        : [];
      if (wheels.length === 0 && !(config && config.hasInlineWheels)) {
        wheels = await fetchManifestWheels(config);
      }
      const requirements = (config && config.requirements) || [];

      if (requirements && requirements.length > 0) {
        const reqsProxy = pyodide.toPy(requirements);
        pyodide.globals.set("__pyodide_init_reqs__", reqsProxy);
        try {
          await pyodide.runPythonAsync(\`
import micropip
if "typing-extensions" in micropip.list():
    micropip.uninstall("typing-extensions")
_reqs = list(dict.fromkeys(["typing-extensions", *[str(_r) for _r in __pyodide_init_reqs__]]))
await micropip.install(_reqs)
\`);
        } catch (reqErr) {
          console.warn("[pyodide-cells worker] micropip requirements warning:", reqErr);
          throw reqErr;
        } finally {
          pyodide.globals.delete("__pyodide_init_reqs__");
          reqsProxy.destroy();
        }
      }

      for (const wheelUrl of wheels) {
        if (!installedWheels.has(wheelUrl)) {
          try {
            await pyodide.runPythonAsync(\`
import micropip
await micropip.install("\${wheelUrl}", deps=False)
\`);
            installedWheels.add(wheelUrl);
            console.log("[pyodide-cells worker] Installed wheel:", wheelUrl);
          } catch (whlErr) {
            console.error("[pyodide-cells worker] Wheel install error:", wheelUrl, whlErr);
            throw whlErr;
          }
        }
      }

      ready = true;
      postMessage({ type: 'status', status: 'ready', message: 'Pyodide runtime initialized' });
    }

    async function executeCellRequest(id, code) {
      if (!ready) {
        postMessage({ id, type: 'result', stdout: '', stderr: 'Pyodide runtime not ready yet.\\n', logs: '', errorStderr: 'Pyodide runtime not ready yet.\\n', result: null, error: true });
        return;
      }

      try {
        pyodide.globals.set("__thebe_user_code__", code);
        const runnerScript = \`
import ast
import inspect
import logging
import sys
import traceback
from io import StringIO

async def _pyodide_bridge_asyncio_run(_coro, *, debug=None, loop_factory=None):
    return await _coro

class _PyodideAsyncioRunRewriter(ast.NodeTransformer):
    def visit_FunctionDef(self, node):
        return node

    def visit_AsyncFunctionDef(self, node):
        return node

    def visit_ClassDef(self, node):
        return node

    def visit_Lambda(self, node):
        return node

    def visit_Call(self, node):
        node = self.generic_visit(node)
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "asyncio"
            and node.func.attr == "run"
        ):
            return ast.copy_location(
                ast.Await(
                    value=ast.Call(
                        func=ast.Name(id="_pyodide_bridge_asyncio_run", ctx=ast.Load()),
                        args=node.args,
                        keywords=node.keywords,
                    )
                ),
                node,
            )
        return node

_active_thebe_log_level = [None]
_log_buf = StringIO()
_err_stream_buf = StringIO()

class _ThebeStdoutCapture(StringIO):
    _thebe_capture = True

    def write(self, _text):
        if _text:
            _lvl = _active_thebe_log_level[0]
            if _lvl is not None:
                if _lvl < logging.ERROR:
                    _log_buf.write(_text)
                else:
                    _err_stream_buf.write(_text)
                return len(_text)
        return super().write(_text)

class _ThebeStderrCapture(StringIO):
    _thebe_capture = True

    def write(self, _text):
        if _text:
            _lvl = _active_thebe_log_level[0]
            if _lvl is not None and _lvl < logging.ERROR:
                _log_buf.write(_text)
            else:
                _err_stream_buf.write(_text)
        return super().write(_text)

_orig_handler_handle = logging.Handler.handle

def _thebe_handler_handle(self, record):
    _prev_lvl = _active_thebe_log_level[0]
    _active_thebe_log_level[0] = getattr(record, "levelno", logging.INFO)
    try:
        return _orig_handler_handle(self, record)
    finally:
        _active_thebe_log_level[0] = _prev_lvl

_stdout_buf = _ThebeStdoutCapture()
_stderr_buf = _ThebeStderrCapture()
_old_out = sys.stdout
_old_err = sys.stderr
_rebound_handlers = []
for _h in list(logging.getLogger().handlers):
    if isinstance(_h, logging.StreamHandler):
        if _h.stream is _old_out or isinstance(_h.stream, _ThebeStdoutCapture):
            _rebound_handlers.append((_h, _h.stream))
            _h.stream = _stdout_buf
        elif _h.stream is _old_err or getattr(_h.stream, "_thebe_capture", False):
            _rebound_handlers.append((_h, _h.stream))
            _h.stream = _stderr_buf
logging.Handler.handle = _thebe_handler_handle
sys.stdout = _stdout_buf
sys.stderr = _stderr_buf
_eval_res = None
_tb_str = ""

try:
    globals().setdefault("__name__", "__main__")
    _parsed = ast.parse(__thebe_user_code__)
    _parsed = _PyodideAsyncioRunRewriter().visit(_parsed)
    ast.fix_missing_locations(_parsed)
    if _parsed.body and isinstance(_parsed.body[-1], ast.Expr):
        _last_expr = ast.Expression(_parsed.body.pop().value)
        ast.fix_missing_locations(_last_expr)
        _exec_code = compile(_parsed, "<stdin>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        _eval_code = compile(_last_expr, "<stdin>", "eval", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        _exec_ret = eval(_exec_code, globals())
        if inspect.iscoroutine(_exec_ret):
            await _exec_ret
        _eval_ret = eval(_eval_code, globals())
        _eval_res = (await _eval_ret) if inspect.iscoroutine(_eval_ret) else _eval_ret
    else:
        _exec_code = compile(_parsed, "<stdin>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        _exec_ret = eval(_exec_code, globals())
        if inspect.iscoroutine(_exec_ret):
            await _exec_ret
except (Exception, SystemExit) as _exc:
    if not isinstance(_exc, SystemExit) or _exc.code not in (None, 0):
        _tb_str = traceback.format_exc()
finally:
    logging.Handler.handle = _orig_handler_handle
    for _h, _orig_stream in _rebound_handlers:
        if getattr(_orig_stream, "_thebe_capture", False):
            _h.stream = _old_out if isinstance(_orig_stream, _ThebeStdoutCapture) else _old_err
        else:
            _h.stream = _orig_stream
    sys.stdout = _old_out
    sys.stderr = _old_err

{
    "stdout": _stdout_buf.getvalue(),
    "stderr": _stderr_buf.getvalue() + _tb_str,
    "logs": _log_buf.getvalue(),
    "errorStderr": _err_stream_buf.getvalue() + _tb_str,
    "result": repr(_eval_res) if _eval_res is not None else None,
    "error": bool(_tb_str)
}
\`;
        const resProxy = await pyodide.runPythonAsync(runnerScript);
        const resObj = resProxy.toJs();
        resProxy.destroy();

        postMessage({
          id,
          type: 'result',
          stdout: resObj.get ? resObj.get('stdout') : resObj.stdout,
          stderr: resObj.get ? resObj.get('stderr') : resObj.stderr,
          logs: resObj.get ? resObj.get('logs') : resObj.logs,
          errorStderr: resObj.get ? resObj.get('errorStderr') : resObj.errorStderr,
          result: resObj.get ? resObj.get('result') : resObj.result,
          error: resObj.get ? Boolean(resObj.get('error')) : Boolean(resObj.error)
        });
      } catch (err) {
        postMessage({
          id,
          type: 'result',
          stdout: '',
          stderr: err.toString(),
          logs: '',
          errorStderr: err.toString(),
          result: null,
          error: true
        });
      }
    }

    onmessage = function(e) {
      const data = e.data;
      if (data.type === 'init') {
        if (!initPromise) {
          initPromise = initRuntime(data.config).catch(err => {
            postMessage({ type: 'status', status: 'failed', message: err.toString() });
          });
        }
        return;
      }

      const { id, code } = data;
      execQueue = execQueue.then(() => executeCellRequest(id, code));
    };
  `;

  function clearInitTimeout() {
    if (activeInitTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(activeInitTimer);
    }
    activeInitTimer = null;
  }

  function startInitTimeout(attemptId, timeoutMs, stageLabel, onTimeout) {
    clearInitTimeout();
    if (typeof setTimeout !== "function" || typeof clearTimeout !== "function") return;
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) return;
    activeInitTimer = setTimeout(() => {
      activeInitTimer = null;
      if (attemptId !== runtimeAttemptId) return;
      if (typeof onTimeout === "function") {
        try {
          onTimeout();
        } catch (_timeoutCleanupErr) {
          // Ignore timeout cleanup errors
        }
      }
      handleRuntimeFailure(`${stageLabel} timed out after ${timeoutMs}ms`, attemptId);
    }, timeoutMs);
  }

  function settlePendingRequests(errorMessage) {
    if (pendingRequests.size === 0) return;
    const message =
      errorMessage ||
      "Pyodide runtime stopped unexpectedly. Previous run was canceled so the cell is no longer stuck.";
    const callbacks = Array.from(pendingRequests.values());
    pendingRequests.clear();
    callbacks.forEach((cb) => {
      try {
        cb({
          stdout: "",
          stderr: message,
          logs: "",
          errorStderr: message,
          result: null,
          error: true,
        });
      } catch (_cbErr) {
        // Ignore callback error
      }
    });
  }

  function cleanupWorker(settlementReason) {
    if (pyodideWorker) {
      try {
        if (typeof pyodideWorker.terminate === "function") {
          pyodideWorker.terminate();
        }
      } catch (_termErr) {
        // Ignore worker termination errors
      }
      pyodideWorker.onmessage = null;
      pyodideWorker.onerror = null;
      pyodideWorker = null;
    }
    if (
      activeWorkerUrl &&
      typeof URL !== "undefined" &&
      typeof URL.revokeObjectURL === "function"
    ) {
      try {
        URL.revokeObjectURL(activeWorkerUrl);
      } catch (_revokeErr) {
        // Ignore URL revocation errors
      }
    }
    activeWorkerUrl = null;
    if (runtimeState === RUNTIME_STATES.READY) {
      runtimeState = RUNTIME_STATES.FAILED;
    }
    if (pendingRequests.size > 0) {
      settlePendingRequests(settlementReason);
    }
  }

  function removeFallbackScript(scriptEl) {
    if (!scriptEl) return;
    try {
      if (typeof scriptEl.remove === "function") {
        scriptEl.remove();
      } else if (
        scriptEl.parentNode &&
        typeof scriptEl.parentNode.removeChild === "function"
      ) {
        scriptEl.parentNode.removeChild(scriptEl);
      }
    } catch (_removeErr) {
      // Ignore script cleanup errors
    }
  }

  function clearRuntimeFailureStatuses(nextMessage) {
    if (typeof document === "undefined") return;
    document.querySelectorAll(".thebelab-cell-status").forEach((statusEl) => {
      if (statusEl.dataset && statusEl.dataset.runtimeFailure === "true") {
        statusEl.textContent = nextMessage || "";
        if (!nextMessage) {
          delete statusEl.dataset.runtimeFailure;
        }
      }
    });
  }

  function formatFailureReason(rawReason) {
    const text = String(rawReason || "Unknown initialization error").trim();
    if (!text) return "Unknown initialization error";
    if (text.includes("Traceback (most recent call last):")) {
      const lines = text.split(/\r?\n/);
      for (let i = lines.length - 1; i >= 0; i -= 1) {
        const trimmed = lines[i].trim();
        if (/^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit):/.test(trimmed)) {
          return trimmed;
        }
      }
      const lastLine = lines
        .map((l) => l.trim())
        .filter(Boolean)
        .pop();
      if (lastLine) return lastLine;
    }
    return text;
  }

  function handleRuntimeFailure(rawReason, attemptId) {
    if (attemptId !== undefined && attemptId !== runtimeAttemptId) return;
    clearInitTimeout();
    if (activeFetchAbortController) {
      try {
        activeFetchAbortController.abort();
      } catch (_abortErr) {
        // Ignore abort errors
      }
      activeFetchAbortController = null;
    }
    if (activeFallbackScript) {
      removeFallbackScript(activeFallbackScript);
      activeFallbackScript = null;
    }

    const detail = formatFailureReason(rawReason);
    pyodideFailureMessage = detail;
    runtimeState = RUNTIME_STATES.FAILED;
    mainThreadPyodide = null;
    installedMainWheels.clear();

    cleanupWorker(`Pyodide runtime failed to initialize: ${detail}`);

    setCellRunButtonsDisabled(true);
    const launchTitle = detail
      ? `Pyodide (WebAssembly): failed (${detail}) — click to retry`
      : "Pyodide (WebAssembly): failed — click to retry";
    const launchFailureAnnouncement = detail
      ? `Pyodide runtime failed to initialize: ${detail}. Activate the launch button to retry.`
      : "Pyodide runtime failed to initialize. Activate the launch button to retry.";
    updateLaunchButtons("failed", launchTitle, launchFailureAnnouncement);

    const cellFailureText = detail
      ? `Runtime initialization failed: ${detail}. Click the Pyodide button above to retry.`
      : "Runtime initialization failed. Click the Pyodide button above to retry.";
    if (typeof document !== "undefined") {
      document.querySelectorAll(".thebelab-cell-status").forEach((statusEl) => {
        statusEl.textContent = cellFailureText;
        if (statusEl.dataset) {
          statusEl.dataset.runtimeFailure = "true";
        }
      });
    }

    trigger("status", { status: "failed", message: detail });
  }

  function initWorker() {
    if (isRuntimeBusy() || isRuntimeReady()) return;
    const attemptId = ++runtimeAttemptId;
    clearInitTimeout();
    if (activeFetchAbortController) {
      try {
        activeFetchAbortController.abort();
      } catch (_abortErr) {
        // Ignore abort errors
      }
      activeFetchAbortController = null;
    }
    if (activeFallbackScript) {
      removeFallbackScript(activeFallbackScript);
      activeFallbackScript = null;
    }
    cleanupWorker();
    runtimeState = RUNTIME_STATES.LOADING;
    pyodideFailureMessage = "";
    clearRuntimeFailureStatuses("Initializing runtime...");
    setCellRunButtonsDisabled(true);
    updateLaunchButtons(
      "loading",
      "Pyodide (WebAssembly): loading",
      "Pyodide runtime is loading. Please wait."
    );

    const config = getConfig();

    try {
      const blob = new Blob([workerCode], { type: "application/javascript" });
      activeWorkerUrl = URL.createObjectURL(blob);
      pyodideWorker = new Worker(activeWorkerUrl);

      pyodideWorker.onmessage = function (e) {
        if (attemptId !== runtimeAttemptId) return;
        const data = e.data;
        if (data.type === "status") {
          if (data.status === "ready") {
            clearInitTimeout();
            runtimeState = RUNTIME_STATES.READY;
            pyodideFailureMessage = "";
            clearRuntimeFailureStatuses("");
            setCellRunButtonsDisabled(false);
            updateLaunchButtons(
              "ready",
              "Pyodide (WebAssembly): ready",
              "Pyodide runtime is ready. Interactive code cells can now be run."
            );
            trigger("status", { status: "ready", message: data.message });
          } else {
            handleRuntimeFailure(data.message, attemptId);
          }
        } else if (data.type === "result") {
          const cb = pendingRequests.get(data.id);
          if (cb) {
            pendingRequests.delete(data.id);
            cb(data);
          }
        }
      };

      pyodideWorker.onerror = function (err) {
        if (attemptId !== runtimeAttemptId) return;
        const wasReady = runtimeState === RUNTIME_STATES.READY;
        const errDetail =
          (err && (err.message || (typeof err.toString === "function" ? err.toString() : ""))) ||
          "Runtime worker crashed";
        const cancelMessage = wasReady
          ? "Pyodide runtime stopped unexpectedly. Previous run was canceled so the cell is no longer stuck."
          : `Pyodide worker failed: ${errDetail}`;
        console.warn("[pyodide-cells] Worker error, falling back to main-thread Pyodide:", err);
        clearInitTimeout();
        cleanupWorker(cancelMessage);
        if (fallbackAttemptedForId !== attemptId) {
          fallbackToMainThread(attemptId, wasReady ? "Runtime worker crashed" : errDetail, wasReady);
        } else {
          handleRuntimeFailure(errDetail, attemptId);
        }
      };

      startInitTimeout(attemptId, config.initTimeoutMs, "Worker initialization");
      pyodideWorker.postMessage({ type: "init", config: config });
    } catch (e) {
      if (attemptId !== runtimeAttemptId) return;
      console.warn("[pyodide-cells] Worker creation failed, falling back to main-thread Pyodide:", e);
      clearInitTimeout();
      cleanupWorker();
      if (fallbackAttemptedForId !== attemptId) {
        fallbackToMainThread(attemptId, e ? e.toString() : "Worker creation failed", false);
      } else {
        handleRuntimeFailure(e ? e.toString() : "Worker creation failed", attemptId);
      }
    }
  }

  async function initMainThreadRuntime(config, attemptId, abortSignal) {
    if (attemptId !== runtimeAttemptId) return;
    if (typeof window === "undefined" || typeof window.loadPyodide !== "function") {
      throw new Error("window.loadPyodide is unavailable after loading Pyodide script");
    }

    const pyodideInstance = await window.loadPyodide();
    if (attemptId !== runtimeAttemptId) return;
    mainThreadPyodide = pyodideInstance;

    const pyodidePackages = config.pyodidePackages || [
      "micropip",
      "pydantic",
      "cryptography",
      "pandas",
      "ssl",
      "sqlite3",
    ];
    await mainThreadPyodide.loadPackage(pyodidePackages);
    if (attemptId !== runtimeAttemptId) return;

    const envProxy = mainThreadPyodide.toPy(config.env || {});
    mainThreadPyodide.globals.set("__pyodide_init_env__", envProxy);
    await mainThreadPyodide.runPythonAsync(`
import os
for _env_k, _env_v in __pyodide_init_env__.items():
    os.environ[str(_env_k)] = str(_env_v)
del __pyodide_init_env__
`);
    envProxy.destroy();
    if (attemptId !== runtimeAttemptId) return;

    if (config.requirements && config.requirements.length > 0) {
      const reqsProxy = mainThreadPyodide.toPy(config.requirements);
      mainThreadPyodide.globals.set("__pyodide_init_reqs__", reqsProxy);
      try {
        await mainThreadPyodide.runPythonAsync(`
import micropip
if "typing-extensions" in micropip.list():
    micropip.uninstall("typing-extensions")
_reqs = list(dict.fromkeys(["typing-extensions", *[str(_r) for _r in __pyodide_init_reqs__]]))
await micropip.install(_reqs)
`);
      } catch (reqErr) {
        console.warn("[pyodide-cells] main thread micropip requirements warning:", reqErr);
        throw reqErr;
      } finally {
        if (mainThreadPyodide && mainThreadPyodide.globals) {
          mainThreadPyodide.globals.delete("__pyodide_init_reqs__");
        }
        reqsProxy.destroy();
      }
      if (attemptId !== runtimeAttemptId) return;
    }

    let wheels = Array.isArray(config.wheels)
      ? config.wheels.filter(isAllowedBrowserWheel)
      : [];
    if (wheels.length === 0 && !config.hasInlineWheels) {
      wheels = await fetchManifestWheels(config, abortSignal);
      if (attemptId !== runtimeAttemptId) return;
    }

    for (const wheelUrl of wheels) {
      if (attemptId !== runtimeAttemptId) return;
      if (!installedMainWheels.has(wheelUrl)) {
        try {
          await mainThreadPyodide.runPythonAsync(`
import micropip
await micropip.install("${wheelUrl}", deps=False)
`);
          if (attemptId !== runtimeAttemptId) return;
          installedMainWheels.add(wheelUrl);
        } catch (whlErr) {
          console.error("[pyodide-cells] main thread failed installing wheel:", wheelUrl, whlErr);
          throw whlErr;
        }
      }
    }

    if (attemptId !== runtimeAttemptId) return;
    clearInitTimeout();
    activeFetchAbortController = null;
    runtimeState = RUNTIME_STATES.READY;
    pyodideFailureMessage = "";
    clearRuntimeFailureStatuses("");
    setCellRunButtonsDisabled(false);
    updateLaunchButtons(
      "ready",
      "Pyodide (WebAssembly): ready",
      "Pyodide runtime is ready. Interactive code cells can now be run."
    );
    trigger("status", { status: "ready", message: "Pyodide runtime initialized (main thread)" });
  }

  function fallbackToMainThread(attemptId, reason, fromCrash) {
    const activeAttemptId =
      attemptId !== undefined ? attemptId : runtimeAttemptId || ++runtimeAttemptId;
    if (activeAttemptId !== runtimeAttemptId) return;
    if (isRuntimeReady()) return;
    if (fallbackAttemptedForId === activeAttemptId) {
      handleRuntimeFailure(reason || "Main-thread fallback already attempted", activeAttemptId);
      return;
    }
    fallbackAttemptedForId = activeAttemptId;

    runtimeState = fromCrash ? RUNTIME_STATES.RECOVERING : RUNTIME_STATES.LOADING;
    setCellRunButtonsDisabled(true);

    if (fromCrash) {
      updateLaunchButtons(
        "recovering",
        "Pyodide (WebAssembly): recovering",
        "Runtime worker crashed. Loading main-thread fallback..."
      );
      if (typeof document !== "undefined") {
        document.querySelectorAll(".thebelab-cell-status").forEach((statusEl) => {
          statusEl.textContent =
            "Runtime worker crashed. Loading main-thread fallback...";
          if (statusEl.dataset) {
            statusEl.dataset.runtimeFailure = "true";
          }
        });
      }
      trigger("status", {
        status: "recovering",
        message: reason || "Runtime worker crashed; switching to main-thread fallback",
      });
    }

    const config = getConfig();
    if (activeFetchAbortController) {
      try {
        activeFetchAbortController.abort();
      } catch (_abortErr) {
        // Ignore abort errors
      }
    }
    activeFetchAbortController =
      typeof AbortController === "function" ? new AbortController() : null;
    const abortSignal = activeFetchAbortController ? activeFetchAbortController.signal : null;

    if (activeFallbackScript) {
      removeFallbackScript(activeFallbackScript);
      activeFallbackScript = null;
    }

    let script = null;
    try {
      script = document.createElement("script");
      activeFallbackScript = script;
      script.src = PYODIDE_CDN_URL;
      if (script.dataset) {
        script.dataset.pyodideFallback = "true";
      } else if (typeof script.setAttribute === "function") {
        script.setAttribute("data-pyodide-fallback", "true");
      }

      startInitTimeout(
        activeAttemptId,
        config.initTimeoutMs,
        "Main-thread Pyodide initialization",
        () => {
          if (activeFetchAbortController) {
            try {
              activeFetchAbortController.abort();
            } catch (_abortErr) {
              // Ignore abort errors
            }
            activeFetchAbortController = null;
          }
          removeFallbackScript(script);
          if (activeFallbackScript === script) {
            activeFallbackScript = null;
          }
        }
      );

      script.onload = async () => {
        if (activeAttemptId !== runtimeAttemptId) {
          removeFallbackScript(script);
          return;
        }
        try {
          await initMainThreadRuntime(config, activeAttemptId, abortSignal);
        } catch (err) {
          if (activeAttemptId !== runtimeAttemptId) return;
          removeFallbackScript(script);
          if (activeFallbackScript === script) {
            activeFallbackScript = null;
          }
          handleRuntimeFailure(
            err ? err.toString() : "Main-thread initialization failed",
            activeAttemptId
          );
        }
      };
      script.onerror = () => {
        if (activeAttemptId !== runtimeAttemptId) {
          removeFallbackScript(script);
          return;
        }
        removeFallbackScript(script);
        if (activeFallbackScript === script) {
          activeFallbackScript = null;
        }
        handleRuntimeFailure("CDN script load error", activeAttemptId);
      };
      document.head.appendChild(script);
    } catch (err) {
      if (script) {
        removeFallbackScript(script);
      }
      if (activeFallbackScript === script) {
        activeFallbackScript = null;
      }
      handleRuntimeFailure(
        err ? err.toString() : "Main-thread fallback setup failed",
        activeAttemptId
      );
    }
  }

  function executeCode(code, callback) {
    if (!isRuntimeReady()) {
      const msg = getNotReadyStatusMessage();
      callback({
        stdout: "",
        stderr: msg,
        logs: "",
        errorStderr: msg,
        result: null,
        error: true,
      });
      return;
    }

    if (pyodideWorker) {
      const id = ++executionId;
      pendingRequests.set(id, callback);
      pyodideWorker.postMessage({ id, code });
    } else if (mainThreadPyodide) {
      const activeAttemptId = runtimeAttemptId;
      mainExecQueue = mainExecQueue.then(async () => {
        if (!mainThreadPyodide || !isRuntimeReady() || activeAttemptId !== runtimeAttemptId) {
          const unavailableMsg =
            "Pyodide runtime stopped unexpectedly. Previous run was canceled so the cell is no longer stuck.";
          callback({
            stdout: "",
            stderr: unavailableMsg,
            logs: "",
            errorStderr: unavailableMsg,
            result: null,
            error: true,
          });
          return;
        }
        try {
          mainThreadPyodide.globals.set("__thebe_user_code__", code);
          const runnerScript = `
import ast
import inspect
import logging
import sys
import traceback
from io import StringIO

async def _pyodide_bridge_asyncio_run(_coro, *, debug=None, loop_factory=None):
    return await _coro

class _PyodideAsyncioRunRewriter(ast.NodeTransformer):
    def visit_FunctionDef(self, node):
        return node

    def visit_AsyncFunctionDef(self, node):
        return node

    def visit_ClassDef(self, node):
        return node

    def visit_Lambda(self, node):
        return node

    def visit_Call(self, node):
        node = self.generic_visit(node)
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "asyncio"
            and node.func.attr == "run"
        ):
            return ast.copy_location(
                ast.Await(
                    value=ast.Call(
                        func=ast.Name(id="_pyodide_bridge_asyncio_run", ctx=ast.Load()),
                        args=node.args,
                        keywords=node.keywords,
                    )
                ),
                node,
            )
        return node

_active_thebe_log_level = [None]
_log_buf = StringIO()
_err_stream_buf = StringIO()

class _ThebeStdoutCapture(StringIO):
    _thebe_capture = True

    def write(self, _text):
        if _text:
            _lvl = _active_thebe_log_level[0]
            if _lvl is not None:
                if _lvl < logging.ERROR:
                    _log_buf.write(_text)
                else:
                    _err_stream_buf.write(_text)
                return len(_text)
        return super().write(_text)

class _ThebeStderrCapture(StringIO):
    _thebe_capture = True

    def write(self, _text):
        if _text:
            _lvl = _active_thebe_log_level[0]
            if _lvl is not None and _lvl < logging.ERROR:
                _log_buf.write(_text)
            else:
                _err_stream_buf.write(_text)
        return super().write(_text)

_orig_handler_handle = logging.Handler.handle

def _thebe_handler_handle(self, record):
    _prev_lvl = _active_thebe_log_level[0]
    _active_thebe_log_level[0] = getattr(record, "levelno", logging.INFO)
    try:
        return _orig_handler_handle(self, record)
    finally:
        _active_thebe_log_level[0] = _prev_lvl

_stdout_buf = _ThebeStdoutCapture()
_stderr_buf = _ThebeStderrCapture()
_old_out = sys.stdout
_old_err = sys.stderr
_rebound_handlers = []
for _h in list(logging.getLogger().handlers):
    if isinstance(_h, logging.StreamHandler):
        if _h.stream is _old_out or isinstance(_h.stream, _ThebeStdoutCapture):
            _rebound_handlers.append((_h, _h.stream))
            _h.stream = _stdout_buf
        elif _h.stream is _old_err or getattr(_h.stream, "_thebe_capture", False):
            _rebound_handlers.append((_h, _h.stream))
            _h.stream = _stderr_buf
logging.Handler.handle = _thebe_handler_handle
sys.stdout = _stdout_buf
sys.stderr = _stderr_buf
_eval_res = None
_tb_str = ""

try:
    globals().setdefault("__name__", "__main__")
    _parsed = ast.parse(__thebe_user_code__)
    _parsed = _PyodideAsyncioRunRewriter().visit(_parsed)
    ast.fix_missing_locations(_parsed)
    if _parsed.body and isinstance(_parsed.body[-1], ast.Expr):
        _last_expr = ast.Expression(_parsed.body.pop().value)
        ast.fix_missing_locations(_last_expr)
        _exec_code = compile(_parsed, "<stdin>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        _eval_code = compile(_last_expr, "<stdin>", "eval", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        _exec_ret = eval(_exec_code, globals())
        if inspect.iscoroutine(_exec_ret):
            await _exec_ret
        _eval_ret = eval(_eval_code, globals())
        _eval_res = (await _eval_ret) if inspect.iscoroutine(_eval_ret) else _eval_ret
    else:
        _exec_code = compile(_parsed, "<stdin>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        _exec_ret = eval(_exec_code, globals())
        if inspect.iscoroutine(_exec_ret):
            await _exec_ret
except (Exception, SystemExit) as _exc:
    if not isinstance(_exc, SystemExit) or _exc.code not in (None, 0):
        _tb_str = traceback.format_exc()
finally:
    logging.Handler.handle = _orig_handler_handle
    for _h, _orig_stream in _rebound_handlers:
        if getattr(_orig_stream, "_thebe_capture", False):
            _h.stream = _old_out if isinstance(_orig_stream, _ThebeStdoutCapture) else _old_err
        else:
            _h.stream = _orig_stream
    sys.stdout = _old_out
    sys.stderr = _old_err

{
    "stdout": _stdout_buf.getvalue(),
    "stderr": _stderr_buf.getvalue() + _tb_str,
    "logs": _log_buf.getvalue(),
    "errorStderr": _err_stream_buf.getvalue() + _tb_str,
    "result": repr(_eval_res) if _eval_res is not None else None,
    "error": bool(_tb_str)
}
`;
          const resProxy = await mainThreadPyodide.runPythonAsync(runnerScript);
          const resObj = resProxy.toJs();
          resProxy.destroy();
          callback({
            stdout: resObj.get ? resObj.get("stdout") : resObj.stdout,
            stderr: resObj.get ? resObj.get("stderr") : resObj.stderr,
            logs: resObj.get ? resObj.get("logs") : resObj.logs,
            errorStderr: resObj.get ? resObj.get("errorStderr") : resObj.errorStderr,
            result: resObj.get ? resObj.get("result") : resObj.result,
            error: resObj.get ? Boolean(resObj.get("error")) : Boolean(resObj.error),
          });
        } catch (err) {
          callback({
            stdout: "",
            stderr: err.toString(),
            logs: "",
            errorStderr: err.toString(),
            result: null,
            error: true,
          });
        }
      });
    } else {
      const errMsg =
        "Pyodide runtime is unavailable (no active worker or main-thread interpreter). Click the Pyodide button above to retry.";
      handleRuntimeFailure(errMsg, runtimeAttemptId);
      callback({
        stdout: "",
        stderr: errMsg,
        logs: "",
        errorStderr: errMsg,
        result: null,
        error: true,
      });
    }
  }

  function getLaunchStatusAnnouncement(status, detailText) {
    if (status === "loading") {
      return "Pyodide runtime is loading. Please wait.";
    }
    if (status === "recovering") {
      return detailText || "Runtime worker crashed. Loading main-thread fallback...";
    }
    if (status === "ready") {
      return "Pyodide runtime is ready. Interactive code cells can now be run.";
    }
    if (status === "failed") {
      return detailText || "Pyodide runtime failed to initialize. Activate the launch button to retry.";
    }
    return detailText || "";
  }

  function ensureLaunchStatusRegion(btn) {
    if (!btn) return null;

    const nextSibling = btn.nextElementSibling || null;
    if (
      nextSibling &&
      nextSibling.classList &&
      typeof nextSibling.classList.contains === "function" &&
      nextSibling.classList.contains("pyodide-launch-status")
    ) {
      return nextSibling;
    }

    const parent = btn.parentNode || null;
    if (parent && parent.children && typeof parent.children.length === "number") {
      const siblings = Array.from(parent.children);
      const idx = siblings.indexOf(btn);
      if (idx !== -1) {
        const candidate = siblings[idx + 1];
        if (
          candidate &&
          candidate.classList &&
          typeof candidate.classList.contains === "function" &&
          candidate.classList.contains("pyodide-launch-status")
        ) {
          return candidate;
        }
      }
    }

    if (btn._pyodideStatusEl) {
      return btn._pyodideStatusEl;
    }

    if (typeof document === "undefined" || typeof document.createElement !== "function") {
      return null;
    }

    const statusEl = document.createElement("span");
    statusEl.className = "pyodide-launch-status";
    if (typeof statusEl.setAttribute === "function") {
      statusEl.setAttribute("role", "status");
      statusEl.setAttribute("aria-live", "polite");
      statusEl.setAttribute("aria-atomic", "true");
    }

    if (parent) {
      if (typeof parent.insertBefore === "function") {
        parent.insertBefore(statusEl, nextSibling);
      } else if (typeof parent.appendChild === "function") {
        parent.appendChild(statusEl);
      }
    } else if (document.body && typeof document.body.appendChild === "function") {
      document.body.appendChild(statusEl);
    }

    btn._pyodideStatusEl = statusEl;
    return statusEl;
  }

  function updateLaunchButtons(status, text, announcement) {
    const liveMessage =
      typeof announcement === "string" && announcement.length > 0
        ? announcement
        : getLaunchStatusAnnouncement(status, text);

    document
      .querySelectorAll(".thebe-launch-button, .pyodide-launch-button")
      .forEach((btn) => {
        btn.classList.remove(
          "thebe-status-loading",
          "thebe-status-building",
          "thebe-status-recovering",
          "thebe-status-ready",
          "thebe-status-failed"
        );
        btn.classList.add(`thebe-status-${status}`);
        btn.setAttribute(
          "aria-busy",
          status === "loading" || status === "recovering" ? "true" : "false"
        );
        btn.title = text;

        const target = btn.querySelector(".loading-text") || btn;
        target.textContent = "";
        const msgSpan = document.createElement("span");
        msgSpan.className = "launch_msg";
        msgSpan.textContent = "Pyodide (WebAssembly): ";
        const statusSpan = document.createElement("span");
        statusSpan.className = "status";
        statusSpan.style.color = "inherit";
        statusSpan.textContent = status === "failed" ? "failed — click to retry" : status;
        target.appendChild(msgSpan);
        target.appendChild(statusSpan);

        const statusRegion = ensureLaunchStatusRegion(btn);
        if (statusRegion) {
          statusRegion.textContent = liveMessage;
        }
      });
  }

  function cleanHeadingText(rawText) {
    return String(rawText || "")
      .replace(/\s+/g, " ")
      .trim()
      .replace(/\s*[\u00B6#]+$/g, "")
      .trim();
  }

  function findHeadingInSection(section) {
    if (!section) return "";
    let heading = null;
    if (section.children && typeof section.children.length === "number") {
      heading = Array.from(section.children).find(
        (child) => child && /^H[1-6]$/i.test(String(child.tagName || ""))
      );
    }
    if (!heading && typeof section.querySelector === "function") {
      heading = section.querySelector("h1, h2, h3, h4, h5, h6");
    }
    if (!heading) return "";

    if (typeof heading.cloneNode === "function" && typeof heading.querySelectorAll === "function") {
      try {
        const clone = heading.cloneNode(true);
        if (clone && typeof clone.querySelectorAll === "function") {
          clone.querySelectorAll(".headerlink").forEach((link) => {
            if (typeof link.remove === "function") {
              link.remove();
            } else if (link.parentNode && typeof link.parentNode.removeChild === "function") {
              link.parentNode.removeChild(link);
            }
          });
          const cleanedClone = cleanHeadingText(clone.textContent);
          if (cleanedClone) return cleanedClone;
        }
      } catch (_cloneErr) {
        // Fall back to direct heading textContent
      }
    }

    return cleanHeadingText(heading.textContent);
  }

  function getEnclosingSectionHeading(block) {
    if (!block) return "";
    let section = null;
    if (typeof block.closest === "function") {
      section = block.closest("section, .section");
    } else {
      let cursor = block.parentNode;
      while (cursor) {
        const tag = String(cursor.tagName || "").toUpperCase();
        const isSectionClass =
          cursor.classList &&
          typeof cursor.classList.contains === "function" &&
          cursor.classList.contains("section");
        if (tag === "SECTION" || isSectionClass) {
          section = cursor;
          break;
        }
        cursor = cursor.parentNode;
      }
    }
    return findHeadingInSection(section);
  }

  function buildCellEditorLabel(block, cellNumber) {
    const baseLabel = `Python interactive code cell ${cellNumber}`;
    const heading = getEnclosingSectionHeading(block);
    return heading ? `${baseLabel}: ${heading}` : baseLabel;
  }

  function measureElementHeight(el) {
    if (!el) return 0;
    const rect =
      typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
    const rectHeight = rect && typeof rect.height === "number" ? rect.height : 0;
    const offsetHeight = typeof el.offsetHeight === "number" ? el.offsetHeight : 0;
    return Math.max(rectHeight, offsetHeight, 0);
  }

  function transformCodeCells() {
    const config = getConfig();
    const selector = config.selector || "div.highlight-python";

    const codeBlocks = document.querySelectorAll(selector);
    codeBlocks.forEach((block, index) => {
      if (block.classList.contains("thebelab-cell")) return;

      const pre = block.querySelector("pre");
      if (!pre) return;

      // Measure static block height and capture original source BEFORE hiding .highlight
      const highlightEl = Array.from(block.children || []).find(
        (child) => child && child.classList && child.classList.contains("highlight")
      );
      const staticBlockHeight = Math.max(
        measureElementHeight(block),
        measureElementHeight(highlightEl),
        measureElementHeight(pre)
      );
      const rawSource =
        typeof pre.innerText === "string" && pre.innerText.length > 0
          ? pre.innerText
          : pre.textContent || "";
      const originalCode = rawSource.trim();

      block.classList.add("thebelab-cell", "thebe-cell");
      block.id = `thebe-codecell-${index}`;

      // Create editor
      const editorWrapper = document.createElement("div");
      editorWrapper.className = "thebelab-input";

      const textarea = document.createElement("textarea");
      textarea.className = "thebe-editor";
      textarea.value = originalCode;
      textarea.spellcheck = false;
      textarea.setAttribute("aria-label", buildCellEditorLabel(block, index + 1));

      // Size rows to full code length so tall blocks do not collapse
      const lineCount = (originalCode.match(/\n/g) || []).length + 1;
      textarea.rows = Math.max(3, lineCount);

      editorWrapper.appendChild(textarea);

      // Create toolbar controls
      const controls = document.createElement("div");
      controls.className = "thebelab-controls";

      const runBtn = document.createElement("button");
      runBtn.type = "button";
      runBtn.className = "thebelab-button thebelab-run-button";
      runBtn.innerHTML = '<span aria-hidden="true">&#9654;</span> Run';
      runBtn.disabled = !isRuntimeReady();
      const initialRuntimeStatus = getRunButtonStatus();
      if (runBtn.dataset) {
        runBtn.dataset.runtimeStatus = initialRuntimeStatus;
      } else if (typeof runBtn.setAttribute === "function") {
        runBtn.setAttribute("data-runtime-status", initialRuntimeStatus);
      }
      runBtn.title = getRunButtonTooltip();

      const clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "thebelab-button thebelab-clear-button";
      clearBtn.textContent = "Clear";
      clearBtn.title = "Clear cell output";

      const resetBtn = document.createElement("button");
      resetBtn.type = "button";
      resetBtn.className = "thebelab-button thebelab-reset-button";
      resetBtn.textContent = "Reset";
      resetBtn.title = "Reset cell code and output";

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "thebelab-button thebelab-copy-button";
      copyBtn.textContent = "Copy";
      copyBtn.title = "Copy cell code";

      const cellStatus = document.createElement("span");
      cellStatus.className = "thebelab-cell-status";
      cellStatus.setAttribute("role", "status");
      cellStatus.setAttribute("aria-live", "polite");
      cellStatus.setAttribute("aria-atomic", "true");
      if (isRuntimeFailed()) {
        cellStatus.textContent = pyodideFailureMessage
          ? `Runtime initialization failed: ${pyodideFailureMessage}. Click the Pyodide button above to retry.`
          : "Runtime initialization failed. Click the Pyodide button above to retry.";
        if (cellStatus.dataset) {
          cellStatus.dataset.runtimeFailure = "true";
        }
      }

      controls.appendChild(runBtn);
      controls.appendChild(clearBtn);
      controls.appendChild(resetBtn);
      controls.appendChild(copyBtn);
      controls.appendChild(cellStatus);

      // Create output container
      const outputArea = document.createElement("div");
      outputArea.className = "jp-OutputArea thebelab-output";
      const outputContent = document.createElement("div");
      outputContent.className = "thebe-output-area";
      outputArea.appendChild(outputContent);

      // Hide original .highlight and pre, then mount vertical interactive sections
      if (highlightEl && highlightEl.style) {
        highlightEl.style.display = "none";
      }
      if (pre.style) {
        pre.style.display = "none";
      }
      block.appendChild(editorWrapper);
      block.appendChild(controls);
      block.appendChild(outputArea);

      let initialEditorHeight = "";
      if (staticBlockHeight > 0 && textarea.style) {
        const currentEditorHeight = measureElementHeight(textarea);
        const targetEditorHeight = Math.max(
          84,
          Math.round(Math.max(staticBlockHeight, currentEditorHeight))
        );
        initialEditorHeight = `${targetEditorHeight}px`;
        textarea.style.height = initialEditorHeight;
      }

      // Execution handler
      function runCurrentCell() {
        if (!isRuntimeReady()) return;
        const code = textarea.value;
        runBtn.disabled = true;
        if (runBtn.dataset) {
          runBtn.dataset.runtimeStatus = "loading";
        }
        runBtn.innerHTML = '<span class="thebe-spin" aria-hidden="true">&#8635;</span> Running...';
        if (cellStatus.dataset) {
          delete cellStatus.dataset.runtimeFailure;
        }
        cellStatus.textContent = "Executing...";

        executeCode(code, (res) => {
          runBtn.disabled = false;
          runBtn.innerHTML = '<span aria-hidden="true">&#9654;</span> Run';
          if (
            res.error !== undefined && res.error !== null
              ? Boolean(res.error)
              : Boolean(res.stderr && res.stderr.trim())
          ) {
            cellStatus.textContent = "Execution completed with errors.";
          } else {
            cellStatus.textContent = "Execution completed.";
          }

          outputContent.innerHTML = "";
          const readyNow = isRuntimeReady();
          runBtn.disabled = !readyNow;
          runBtn.title = getRunButtonTooltip();
          const currentRuntimeStatus = getRunButtonStatus();
          if (runBtn.dataset) {
            runBtn.dataset.runtimeStatus = currentRuntimeStatus;
          } else if (typeof runBtn.setAttribute === "function") {
            runBtn.setAttribute("data-runtime-status", currentRuntimeStatus);
          }

          const classified = splitStderrOutput(res);
          let hasOutput = false;

          if (classified.logs && classified.logs.trim()) {
            hasOutput = true;
            const logPre = document.createElement("pre");
            logPre.className = "thebe-log";
            logPre.textContent = classified.logs;
            outputContent.appendChild(logPre);
          }

          if (res.stdout && res.stdout.trim()) {
            hasOutput = true;
            const outPre = document.createElement("pre");
            outPre.className = "thebe-stdout";
            outPre.textContent = res.stdout;
            outputContent.appendChild(outPre);
          }

          if (classified.errorStderr && classified.errorStderr.trim()) {
            hasOutput = true;
            const errPre = document.createElement("pre");
            errPre.className = "thebe-stderr";
            errPre.textContent = classified.errorStderr;
            outputContent.appendChild(errPre);
          }

          if (res.result && res.result !== "None") {
            hasOutput = true;
            const resPre = document.createElement("pre");
            resPre.className = "thebe-result";
            resPre.textContent = res.result;
            outputContent.appendChild(resPre);
          }

          if (!hasOutput) {
            const emptyNotice = document.createElement("div");
            emptyNotice.className = "thebe-no-output";
            emptyNotice.textContent = "<Execution finished with no output>";
            outputContent.appendChild(emptyNotice);
          }
        });
      }

      async function copyCurrentCell() {
        const codeToCopy = textarea.value;
        if (cellStatus.dataset) {
          delete cellStatus.dataset.runtimeFailure;
        }
        if (
          typeof navigator !== "undefined" &&
          navigator.clipboard &&
          typeof navigator.clipboard.writeText === "function"
        ) {
          try {
            await navigator.clipboard.writeText(codeToCopy);
            cellStatus.textContent = "Copied code to clipboard.";
          } catch (_clipErr) {
            cellStatus.textContent =
              "Clipboard access denied. Select code in the editor and press Ctrl+C.";
          }
          return;
        }

        let fallbackCopied = false;
        try {
          if (
            typeof document !== "undefined" &&
            typeof document.execCommand === "function" &&
            document.body &&
            typeof document.body.appendChild === "function"
          ) {
            const helper = document.createElement("textarea");
            helper.value = codeToCopy;
            if (typeof helper.setAttribute === "function") {
              helper.setAttribute("readonly", "");
            }
            if (helper.style) {
              helper.style.position = "fixed";
              helper.style.opacity = "0";
              helper.style.pointerEvents = "none";
            }
            document.body.appendChild(helper);
            if (typeof helper.select === "function") {
              helper.select();
            }
            fallbackCopied = Boolean(document.execCommand("copy"));
            removeFallbackScript(helper);
          }
        } catch (_execErr) {
          fallbackCopied = false;
        }

        cellStatus.textContent = fallbackCopied
          ? "Copied code to clipboard."
          : "Clipboard unavailable. Select code in the editor and press Ctrl+C.";
      }

      runBtn.addEventListener("click", runCurrentCell);

      clearBtn.addEventListener("click", () => {
        outputContent.innerHTML = "";
        if (cellStatus.dataset) {
          delete cellStatus.dataset.runtimeFailure;
        }
        cellStatus.textContent = "";
      });

      resetBtn.addEventListener("click", () => {
        textarea.value = originalCode;
        if (initialEditorHeight && textarea.style) {
          textarea.style.height = initialEditorHeight;
        }
        outputContent.innerHTML = "";
        if (cellStatus.dataset) {
          delete cellStatus.dataset.runtimeFailure;
        }
        cellStatus.textContent = "Cell reset to original code.";
      });

      copyBtn.addEventListener("click", () => {
        void copyCurrentCell();
      });

      // Shift+Enter / Ctrl+Enter / Cmd+Enter shortcut
      textarea.addEventListener("keydown", (e) => {
        if ((e.shiftKey || e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          if (isRuntimeReady()) {
            runCurrentCell();
          } else {
            cellStatus.textContent = getNotReadyStatusMessage();
          }
        }
      });
    });
  }

  function bootstrap() {
    transformCodeCells();
    initWorker();
  }

  if (typeof window !== "undefined") {
    window.pyodideRuntime = {
      on: on,
      trigger: trigger,
      bootstrap: bootstrap,
      transformCodeCells: transformCodeCells,
      updateLaunchButtons: updateLaunchButtons,
      getConfig: getConfig,
      executeCode: executeCode,
      status: () => runtimeState,
    };
    window.thebelab = window.pyodideRuntime;

    window.initPyodide = function () {
      bootstrap();
    };
    window.initThebe = window.initPyodide;
  }

  function bindLaunchButtons() {
    if (typeof document === "undefined") return;
    document
      .querySelectorAll(".thebe-launch-button, .pyodide-launch-button")
      .forEach((btn) => {
        if (!btn.getAttribute("onclick") && !btn.dataset.pyodideBound) {
          btn.dataset.pyodideBound = "true";
          btn.addEventListener("click", bootstrap);
        }
      });
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", bindLaunchButtons);
    } else {
      bindLaunchButtons();
    }
  }
})();
