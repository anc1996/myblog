"""
公共代码演练场安全运行底座 (code_runner.py)。

安全架构（三层纵深隔离，前后台统一，零服务端执行）：
1. JavaScript / Python 运行于无 `allow-same-origin` 的受限隔离引导页
   (`<iframe sandbox="allow-scripts" referrerpolicy="no-referrer">`) 内部创建的专用 Worker；
2. 专用 Worker 在加载用户代码前不可逆清空网络与子 Worker 全局对象，
   且引导页附带固定脚本 SHA-256 哈希与严格 HTTP CSP，阻断 Cookie、父页 DOM、CSRF 与外联；
3. HTML 预览由前端在独立 `<iframe sandbox="allow-scripts" referrerpolicy="no-referrer">`
   中以置顶 CSP 元标签与一次性随机令牌消息桥渲染，严禁 `allow-same-origin`；
4. 所有沙盒路由视图本身零数据库查询、零模板插值用户数据、零 `Set-Cookie`。
"""

from __future__ import annotations

import base64
import hashlib
import html
import os
import re
import urllib.parse
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.urls import reverse
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET


PYODIDE_VERSION = "314.0.8"
DEFAULT_PYODIDE_URL_PREFIX = f"/embed-runtime/pyodide/{PYODIDE_VERSION}/"
RUNNABLE_LANGUAGES: frozenset[str] = frozenset({"python", "javascript", "html"})

CODE_RUNNER_MAX_CODE_BYTES = 128 * 1024
CODE_RUNNER_MAX_STDIN_BYTES = 16 * 1024
CODE_RUNNER_MAX_OUTPUT_BYTES = 64 * 1024
CODE_RUNNER_MAX_OUTPUT_LINES = 1000
CODE_RUNNER_JS_TIMEOUT_MS = 5000
CODE_RUNNER_PY_BOOT_TIMEOUT_MS = 30000
CODE_RUNNER_PY_RUN_TIMEOUT_MS = 10000

PYODIDE_ALLOWED_FILES: dict[str, str] = {
    "pyodide.js": "application/javascript; charset=utf-8",
    "pyodide.mjs": "application/javascript; charset=utf-8",
    "pyodide.asm.mjs": "application/javascript; charset=utf-8",
    "pyodide.asm.wasm": "application/wasm",
    "python_stdlib.zip": "application/zip",
    "pyodide-lock.json": "application/json; charset=utf-8",
}

_SAFE_PREFIX_PATH_RE = re.compile(r"^/[A-Za-z0-9._/\-]*/$", re.ASCII)
_SAFE_ABS_PREFIX_RE = re.compile(
    r"^https?://[A-Za-z0-9.\-:]+/[A-Za-z0-9._/\-]*/$",
    re.ASCII,
)


def _has_dotdot_segment(url_or_path: str) -> bool:
    parsed_path = urllib.parse.urlsplit(url_or_path).path
    return ".." in parsed_path.split("/")


def resolve_pyodide_runtime_prefix(request=None) -> str:
    """
    解析离线 Pyodide 运行时只读前缀（Fail-Closed）。
    - 开发与生产默认统一为 `/embed-runtime/pyodide/314.0.8/`；
    - 传入 request 且为站内相对路径时展开为绝对 URL，供不透明源 Worker 加载。
    """
    raw = getattr(settings, "MYBLOG_CODE_RUNNER_PYODIDE_URL", None)
    if raw is None:
        raw = os.environ.get("MYBLOG_CODE_RUNNER_PYODIDE_URL", DEFAULT_PYODIDE_URL_PREFIX)
    if not isinstance(raw, str):
        return ""
    candidate = raw.strip() or DEFAULT_PYODIDE_URL_PREFIX
    if not candidate.endswith("/"):
        candidate += "/"
    if _has_dotdot_segment(candidate):
        return ""

    if candidate.startswith("/") and not candidate.startswith("//"):
        if not _SAFE_PREFIX_PATH_RE.fullmatch(candidate):
            return ""
        if request is not None and hasattr(request, "build_absolute_uri"):
            abs_url = request.build_absolute_uri(candidate)
            if _has_dotdot_segment(abs_url):
                return ""
            return abs_url if _SAFE_ABS_PREFIX_RE.fullmatch(abs_url) else ""
        return candidate

    return candidate if _SAFE_ABS_PREFIX_RE.fullmatch(candidate) and not _has_dotdot_segment(candidate) else ""


def resolve_ace_base_url() -> str:
    static_url = (getattr(settings, "STATIC_URL", "/static/") or "/static/").rstrip("/")
    return f"{static_url}/vendor/ace/"


def get_code_runner_frontend_config(request=None) -> dict:
    """生成注入给前后台共享执行控制器的只读配置（不含任何用户或凭据数据）。"""
    return {
        "sandboxJsUrl": reverse("content_blocks_code_runner_sandbox_js"),
        "sandboxPyUrl": reverse("content_blocks_code_runner_sandbox_py"),
        "pyodideBaseUrl": resolve_pyodide_runtime_prefix(request=request),
        "aceBaseUrl": resolve_ace_base_url(),
        "runnableLanguages": sorted(RUNNABLE_LANGUAGES),
        "limits": {
            "maxCodeBytes": CODE_RUNNER_MAX_CODE_BYTES,
            "maxStdinBytes": CODE_RUNNER_MAX_STDIN_BYTES,
            "maxOutputBytes": CODE_RUNNER_MAX_OUTPUT_BYTES,
            "maxOutputLines": CODE_RUNNER_MAX_OUTPUT_LINES,
            "jsTimeoutMs": CODE_RUNNER_JS_TIMEOUT_MS,
            "pyBootTimeoutMs": CODE_RUNNER_PY_BOOT_TIMEOUT_MS,
            "pyRunTimeoutMs": CODE_RUNNER_PY_RUN_TIMEOUT_MS,
        },
    }


# 固定隔离引导脚本：字节内容编译期恒定，凭 SHA-256 哈希受 HTTP CSP 锁定。
# 只接受来自 window.parent 的单次 MessagePort 握手；绝不从消息读取 Pyodide URL。
SANDBOX_BOOTSTRAP_SCRIPT = r"""
(function () {
  "use strict";
  var MAX_OUT_BYTES = 65536;
  var MAX_OUT_LINES = 1000;
  var LOCKED_GLOBALS = [
    "fetch",
    "XMLHttpRequest",
    "WebSocket",
    "EventSource",
    "importScripts",
    "Worker",
    "SharedWorker",
    "BroadcastChannel",
    "caches",
    "indexedDB"
  ];

  var mode = document.body ? (document.body.getAttribute("data-runner-mode") || "") : "";
  var trustedPyBase = document.body ? (document.body.getAttribute("data-pyodide-base") || "") : "";
  var port = null;
  var handshaken = false;

  var jsWorker = null;
  var jsBlobUrl = null;
  var jsRunId = null;

  var pyWorker = null;
  var pyBlobUrl = null;
  var pyRunId = null;

  var outBytes = 0;
  var outLines = 0;
  var outTruncated = false;

  function resetOutputBudget() {
    outBytes = 0;
    outLines = 0;
    outTruncated = false;
  }

  function forwardOutput(runId, kind, text, killFn, resetWorker) {
    if (!port) return;
    if (outTruncated) return;
    var s = String(text == null ? "" : text);
    var lineInc = s ? s.split("\n").length : 1;
    var byteInc = s.length * 2;
    if (outBytes + byteInc > MAX_OUT_BYTES || outLines + lineInc > MAX_OUT_LINES) {
      outTruncated = true;
      port.postMessage({
        runId: runId,
        kind: "truncated",
        text: "输出已达到上限（64 KiB 或 1000 行），已自动截断并终止本次执行。"
      });
      if (typeof killFn === "function") killFn();
      port.postMessage({ runId: runId, kind: "done", truncated: true, workerReset: !!resetWorker });
      return;
    }
    outBytes += byteInc;
    outLines += lineInc;
    port.postMessage({ runId: runId, kind: kind, text: s });
  }

  function buildLockdownSnippet() {
    return (
      "(() => {" +
      "  const _keys = " + JSON.stringify(LOCKED_GLOBALS) + ";" +
      "  for (let _obj = self; _obj && _obj !== Object.prototype; _obj = Object.getPrototypeOf(_obj)) {" +
      "    for (const _k of _keys) {" +
      "      try { Object.defineProperty(_obj, _k, { value: undefined, writable: false, configurable: false }); } catch (_) {}" +
      "    }" +
      "  }" +
      "  for (let _nav = self.navigator; _nav && _nav !== Object.prototype; _nav = Object.getPrototypeOf(_nav)) {" +
      "    try { Object.defineProperty(_nav, 'sendBeacon', { value: undefined, writable: false, configurable: false }); } catch (_) {}" +
      "  }" +
      "})();"
    );
  }

  function killJsWorker() {
    if (jsWorker) {
      try { jsWorker.terminate(); } catch (_) {}
      jsWorker = null;
    }
    if (jsBlobUrl) {
      try { URL.revokeObjectURL(jsBlobUrl); } catch (_) {}
      jsBlobUrl = null;
    }
    jsRunId = null;
  }

  function killPyWorker() {
    if (pyWorker) {
      try { pyWorker.terminate(); } catch (_) {}
      pyWorker = null;
    }
    if (pyBlobUrl) {
      try { URL.revokeObjectURL(pyBlobUrl); } catch (_) {}
      pyBlobUrl = null;
    }
    pyRunId = null;
  }

  function runJavaScript(runId, code, stdinText) {
    killJsWorker();
    resetOutputBudget();
    jsRunId = runId;

    var lockdownSnippet = buildLockdownSnippet();
    var userCode = String(code || "");
    var userLineCount = userCode ? userCode.replace(/\r\n/g, "\n").split("\n").length : 1;

    var workerPrefix =
      '"use strict";\n' +
      "const __RUN_ID = " + JSON.stringify(runId) + ";\n" +
      "const __RAW_STDIN = " + JSON.stringify(String(stdinText || "")) + ";\n" +
      "const __STDIN_LINES = __RAW_STDIN.length ? __RAW_STDIN.replace(/\\r\\n/g, '\\n').split('\\n') : [];\n" +
      "let __stdinIdx = 0;\n" +
      "const __send = (kind, text) => self.postMessage({ runId: __RUN_ID, kind, text: String(text == null ? '' : text) });\n" +
      "const __fmtOne = (v) => {\n" +
      "  if (typeof v === 'string') return v;\n" +
      "  if (v instanceof Error) return v.stack || (v.name + ': ' + v.message);\n" +
      "  if (typeof v === 'undefined') return 'undefined';\n" +
      "  if (typeof v === 'symbol') return String(v);\n" +
      "  try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }\n" +
      "};\n" +
      "const __fmt = (args) => Array.prototype.map.call(args, __fmtOne).join(' ');\n" +
      "self.console = {\n" +
      "  log: (...a) => __send('stdout', __fmt(a)),\n" +
      "  info: (...a) => __send('stdout', __fmt(a)),\n" +
      "  debug: (...a) => __send('stdout', __fmt(a)),\n" +
      "  dir: (...a) => __send('stdout', __fmt(a)),\n" +
      "  table: (...a) => __send('stdout', __fmt(a)),\n" +
      "  warn: (...a) => __send('stderr', __fmt(a)),\n" +
      "  error: (...a) => __send('stderr', __fmt(a)),\n" +
      "  clear: () => {}\n" +
      "};\n" +
      "self.readline = () => (__stdinIdx < __STDIN_LINES.length ? __STDIN_LINES[__stdinIdx++] : null);\n" +
      "self.addEventListener('unhandledrejection', (ev) => {\n" +
      "  const r = ev && ev.reason;\n" +
      "  __send('error', r && r.stack ? r.stack : String(r));\n" +
      "});\n" +
      lockdownSnippet + "\n" +
      "(async () => {\n" +
      "  const __t0 = performance.now();\n" +
      "  try {\n";

    var workerSuffix =
      "\n" +
      "  } catch (err) {\n" +
      "    __send('error', err && err.stack ? err.stack : String(err));\n" +
      "  } finally {\n" +
      "    self.postMessage({ runId: __RUN_ID, kind: 'done', runMs: Math.round(performance.now() - __t0) });\n" +
      "  }\n" +
      "})();\n";

    // 记录用户代码在包装脚本中的精确起始行偏移，仅在可确定映射回用户源码区间时改写报错行号
    var jsLineOffset = workerPrefix.split("\n").length - 1;
    function remapJsErrorText(rawText) {
      return String(rawText == null ? "" : rawText).replace(
        /blob:[^\s):]+:(\d+):(\d+)/g,
        function (match, lineStr, colStr) {
          var mapped = parseInt(lineStr, 10) - jsLineOffset;
          if (mapped >= 1 && mapped <= userLineCount) {
            return "<user>:" + mapped + ":" + colStr;
          }
          return match;
        }
      );
    }

    var workerSrc = workerPrefix + userCode + workerSuffix;
    var blob = new Blob([workerSrc], { type: "application/javascript" });
    jsBlobUrl = URL.createObjectURL(blob);
    jsWorker = new Worker(jsBlobUrl);
    jsWorker.onmessage = function (ev) {
      var d = ev.data || {};
      if (d.runId !== jsRunId) return;
      if (d.kind === "stdout" || d.kind === "stderr" || d.kind === "error") {
        var outText = d.kind === "error" ? remapJsErrorText(d.text) : d.text;
        forwardOutput(jsRunId, d.kind, outText, killJsWorker, false);
      } else if (d.kind === "done") {
        if (port && !outTruncated) {
          port.postMessage({ runId: jsRunId, kind: "done", runMs: d.runMs || 0 });
        }
        killJsWorker();
      }
    };
    jsWorker.onerror = function (ev) {
      var msg = (ev && ev.message) ? ev.message : "JavaScript 运行时错误";
      if (ev && typeof ev.lineno === "number" && ev.lineno > 0) {
        var mappedLine = ev.lineno - jsLineOffset;
        if (mappedLine >= 1 && mappedLine <= userLineCount) {
          msg = msg + " (第 " + mappedLine + " 行)";
        }
      }
      if (port && jsRunId && !outTruncated) {
        port.postMessage({ runId: jsRunId, kind: "error", text: msg });
        port.postMessage({ runId: jsRunId, kind: "done", runMs: 0 });
      }
      killJsWorker();
    };
  }

  function ensurePyWorker() {
    if (pyWorker) return pyWorker;
    if (!trustedPyBase) return null;

    var lockdownSnippet = buildLockdownSnippet();

    var workerSrc =
      '"use strict";\n' +
      "const PYODIDE_BASE = " + JSON.stringify(trustedPyBase) + ";\n" +
      "let pyodide = null;\n" +
      "let runSeq = 0;\n" +
      "async function boot(runId) {\n" +
      "  const t0 = performance.now();\n" +
      "  importScripts(PYODIDE_BASE + 'pyodide.js');\n" +
      "  pyodide = await self.loadPyodide({ indexURL: PYODIDE_BASE });\n" +
      "  " + lockdownSnippet + "\n" +
      "  self.postMessage({ runId, kind: 'py_ready', bootMs: Math.round(performance.now() - t0) });\n" +
      "}\n" +
      "self.onmessage = async (ev) => {\n" +
      "  const msg = ev.data || {};\n" +
      "  if (msg.type !== 'run_python') return;\n" +
      "  const runId = msg.runId;\n" +
      "  try {\n" +
      "    if (!pyodide) {\n" +
      "      self.postMessage({ runId, kind: 'loading', text: '正在加载离线 Python 3.14 运行时…' });\n" +
      "      await boot(runId);\n" +
      "    }\n" +
      "    const tRun = performance.now();\n" +
      "    runSeq += 1;\n" +
      "    const rawStdin = String(msg.stdin || '');\n" +
      "    const stdinLines = rawStdin.length ? rawStdin.replace(/\\r\\n/g, '\\n').split('\\n') : [];\n" +
      "    let stdinIdx = 0;\n" +
      "    pyodide.setStdout({ batched: (s) => self.postMessage({ runId, kind: 'stdout', text: s }) });\n" +
      "    pyodide.setStderr({ batched: (s) => self.postMessage({ runId, kind: 'stderr', text: s }) });\n" +
      "    pyodide.setStdin({\n" +
      "      stdin: () => (stdinIdx < stdinLines.length ? (stdinLines[stdinIdx++] + '\\n') : null)\n" +
      "    });\n" +
      "    const globals = pyodide.toPy({ __name__: '__main__' });\n" +
      "    pyodide.globals.set('_cb_run_dir', '/tmp/cb_run_' + runSeq);\n" +
      "    await pyodide.runPythonAsync('import os, shutil; shutil.rmtree(_cb_run_dir, ignore_errors=True); os.makedirs(_cb_run_dir, exist_ok=True); os.chdir(_cb_run_dir)');\n" +
      "    try {\n" +
      "      await pyodide.runPythonAsync(String(msg.code || ''), { globals });\n" +
      "    } finally {\n" +
      "      globals.destroy();\n" +
      "    }\n" +
      "    self.postMessage({ runId, kind: 'done', runMs: Math.round(performance.now() - tRun) });\n" +
      "  } catch (err) {\n" +
      "    const txt = (err && err.message) ? err.message : String(err);\n" +
      "    self.postMessage({ runId, kind: 'error', text: txt });\n" +
      "    self.postMessage({ runId, kind: 'done', runMs: 0 });\n" +
      "  }\n" +
      "};\n";

    var blob = new Blob([workerSrc], { type: "application/javascript" });
    pyBlobUrl = URL.createObjectURL(blob);
    pyWorker = new Worker(pyBlobUrl);
    pyWorker.onmessage = function (ev) {
      var d = ev.data || {};
      if (d.runId !== pyRunId) return;
      if (d.kind === "py_ready") {
        if (port) port.postMessage({ runId: pyRunId, kind: "py_ready", bootMs: d.bootMs || 0 });
        return;
      }
      if (d.kind === "loading") {
        if (port) port.postMessage({ runId: pyRunId, kind: "loading", text: d.text || "" });
      } else if (d.kind === "stdout" || d.kind === "stderr" || d.kind === "error") {
        forwardOutput(pyRunId, d.kind, d.text, killPyWorker, true);
      } else if (d.kind === "done") {
        if (port && !outTruncated) {
          port.postMessage({ runId: pyRunId, kind: "done", runMs: d.runMs || 0 });
        }
        pyRunId = null;
      }
    };
    pyWorker.onerror = function (ev) {
      var msg = (ev && ev.message) ? ev.message : "Python 运行时初始化或执行失败";
      if (port && pyRunId && !outTruncated) {
        port.postMessage({ runId: pyRunId, kind: "error", text: msg });
        port.postMessage({ runId: pyRunId, kind: "done", runMs: 0, workerReset: true });
      }
      killPyWorker();
    };
    return pyWorker;
  }

  window.addEventListener("message", function (ev) {
    if (ev.source !== window.parent) return;
    if (handshaken) return;
    if (ev.data && ev.data.type === "cb_code_runner_handshake" && ev.ports && ev.ports[0]) {
      handshaken = true;
      port = ev.ports[0];
      port.onmessage = function (pev) {
        var m = pev.data || {};
        if (m.type === "run_js" && mode === "js") {
          runJavaScript(m.runId, m.code, m.stdin);
        } else if (m.type === "stop_js" && mode === "js") {
          killJsWorker();
          port.postMessage({ runId: m.runId, kind: "stopped" });
        } else if (m.type === "run_python" && mode === "py") {
          resetOutputBudget();
          pyRunId = m.runId;
          var w = ensurePyWorker();
          if (!w) {
            port.postMessage({ runId: m.runId, kind: "error", text: "离线 Python 运行时地址未配置。" });
            port.postMessage({ runId: m.runId, kind: "done", runMs: 0 });
            pyRunId = null;
            return;
          }
          w.postMessage({ type: "run_python", runId: m.runId, code: m.code, stdin: m.stdin || "" });
        } else if (m.type === "stop_python" && mode === "py") {
          killPyWorker();
          port.postMessage({ runId: m.runId, kind: "stopped" });
        }
      };
      port.postMessage({ kind: "handshake_ok", mode: mode });
    }
  });

  // 脚本执行就绪后立即通知父页，避免第三方代理/扩展注入外链拖慢 iframe load 事件
  if (window.parent && window.parent !== window) {
    try {
      window.parent.postMessage({ type: "cb_code_runner_bootstrap_ready", mode: mode }, "*");
    } catch (_) {}
  }
})();
""".strip()

SANDBOX_SCRIPT_SHA256 = "sha256-" + base64.b64encode(
    hashlib.sha256(SANDBOX_BOOTSTRAP_SCRIPT.encode("utf-8")).digest()
).decode("ascii")


def _build_sandbox_html(mode: str, pyodide_base: str = "") -> str:
    safe_mode = html.escape(mode, quote=True)
    safe_py = html.escape(pyodide_base, quote=True)
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>Code Sandbox</title></head>'
        f'<body data-runner-mode="{safe_mode}" data-pyodide-base="{safe_py}">'
        f"<script>{SANDBOX_BOOTSTRAP_SCRIPT}</script></body></html>"
    )


def _sandbox_response(body: str, csp: str, *, vary_host: bool = False) -> HttpResponse:
    resp = HttpResponse(body, content_type="text/html; charset=utf-8")
    resp["Content-Security-Policy"] = csp
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Referrer-Policy"] = "no-referrer"
    resp["Cache-Control"] = "no-cache"
    if vary_host:
        resp["Vary"] = "Host"
    return resp


@require_GET
@xframe_options_sameorigin
def code_runner_sandbox_js_view(request):
    """固定 JavaScript 隔离引导页：零数据库、零用户输入、严格 CSP。"""
    csp = (
        f"sandbox allow-scripts; default-src 'none'; "
        f"script-src '{SANDBOX_SCRIPT_SHA256}' blob:; "
        f"worker-src blob:; connect-src 'none'; "
        f"base-uri 'none'; form-action 'none'; object-src 'none'; frame-src 'none'; "
        f"frame-ancestors 'self';"
    )
    return _sandbox_response(_build_sandbox_html("js"), csp)


@require_GET
@xframe_options_sameorigin
def code_runner_sandbox_py_view(request):
    """固定 Python(Pyodide) 隔离引导页：仅精确放行只读 Pyodide 前缀，不放行 'self'。"""
    py_prefix = resolve_pyodide_runtime_prefix(request=request)
    if not py_prefix:
        return HttpResponse(
            "Pyodide runtime prefix is not configured.",
            status=503,
            content_type="text/plain; charset=utf-8",
        )
    csp = (
        f"sandbox allow-scripts; default-src 'none'; "
        f"script-src '{SANDBOX_SCRIPT_SHA256}' {py_prefix} blob: 'wasm-unsafe-eval'; "
        f"worker-src blob:; connect-src {py_prefix} blob:; "
        f"base-uri 'none'; form-action 'none'; object-src 'none'; frame-src 'none'; "
        f"frame-ancestors 'self';"
    )
    return _sandbox_response(_build_sandbox_html("py", py_prefix), csp, vary_host=True)


@require_GET
def dev_pyodide_runtime_view(request, filename: str):
    """
    仅开发环境（DEBUG=True）生效：以与生产 Nginx `/embed-runtime/` 完全一致的 CORS 与 MIME
    托管白名单内的 6 个 Pyodide 核心文件，避免开发与生产路径/CORS 行为分裂。
    """
    if not settings.DEBUG:
        raise Http404("Not available outside DEBUG mode.")
    content_type = PYODIDE_ALLOWED_FILES.get(filename)
    if not content_type:
        raise Http404("File not allowed.")
    vendor_root = (Path(settings.BASE_DIR) / "myblog" / "static" / "vendor" / "pyodide").resolve()
    target = (vendor_root / filename).resolve()
    if target.parent != vendor_root or not target.is_file():
        raise Http404("Pyodide runtime file not found. Run scripts/sync_vendor_assets.py sync.")
    resp = FileResponse(target.open("rb"), content_type=content_type)
    resp["Access-Control-Allow-Origin"] = "*"
    resp["Cross-Origin-Resource-Policy"] = "cross-origin"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "public, max-age=86400"
    return resp
