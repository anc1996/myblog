/**
 * 公共代码演练场共享浏览器执行引擎 (code-runner-engine.js)
 *
 * 职责与安全边界（前台与 Wagtail 后台共用，零页面类型硬编码）：
 * 1. 按需懒加载：页面初载零请求，仅在用户显式点击「运行」或进入编辑态时初始化沙箱/Ace；
 * 2. JavaScript / Python 经无 `allow-same-origin` 的固定隔离引导页 + MessagePort + 专用 Worker 执行，
 *    支持超时强杀、手动停止、每页单活互斥与收发双端输出限额；
 * 3. HTML 在独立 `<iframe sandbox="allow-scripts" referrerpolicy="no-referrer">` 中通过置顶 CSP 元标签
 *    与一次性令牌消息桥渲染，停止时立即卸载 `srcdoc` 并跳转 `about:blank` 释放资源；
 * 4. 所有控制台输出仅传递纯文本数据，由调用方以 `textContent` 安全渲染（零 innerHTML）。
 */

(function (window, document) {
    "use strict";

    var RUNNABLE_LANGUAGES = {
        python: true,
        javascript: true,
        html: true
    };

    var LIMITS = {
        maxCodeBytes: 128 * 1024,
        maxStdinBytes: 16 * 1024,
        maxOutputBytes: 64 * 1024,
        maxOutputLines: 1000,
        jsTimeoutMs: 5000,
        pyBootTimeoutMs: 30000,
        pyRunTimeoutMs: 10000
    };

    var DEFAULT_SANDBOX_JS = "/code-runner/sandbox/js/";
    var DEFAULT_SANDBOX_PY = "/code-runner/sandbox/py/";
    var DEFAULT_ACE_BASE = "/static/vendor/ace/";
    var currentScriptEl = document.currentScript;

    function discoverDefaultAceBase() {
        var el =
            (currentScriptEl && currentScriptEl.getAttribute && currentScriptEl.getAttribute("data-ace-base-url"))
                ? currentScriptEl
                : document.querySelector("script[data-ace-base-url]");
        var fromScript = el && el.getAttribute("data-ace-base-url");
        return normalizeBaseUrl(fromScript, DEFAULT_ACE_BASE);
    }

    var HTML_PREVIEW_CSP =
        '<meta http-equiv="Content-Security-Policy" content="' +
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; " +
        "img-src data: blob:; font-src data:; connect-src 'none'; " +
        "form-action 'none'; base-uri 'none'; frame-src 'none'; object-src 'none';" +
        '">';

    var runSeq = 0;
    var MAX_LIVE_HTML_SESSIONS = 2;
    var activeWorkerSession = null;
    var activeHtmlSessions = [];
    var sandboxPromises = { js: null, py: null };
    var sandboxInstances = { js: null, py: null };
    var pyBooted = false;
    var aceLoadPromise = null;

    function utf8ByteLength(text) {
        var str = String(text == null ? "" : text);
        if (typeof TextEncoder === "function") {
            return new TextEncoder().encode(str).length;
        }
        if (typeof Blob === "function") {
            return new Blob([str]).size;
        }
        return str.length * 2;
    }

    function randomToken() {
        if (window.crypto && typeof window.crypto.getRandomValues === "function") {
            var bytes = new Uint8Array(12);
            window.crypto.getRandomValues(bytes);
            return Array.prototype.map.call(bytes, function (b) {
                return b.toString(16).padStart(2, "0");
            }).join("");
        }
        return "tok_" + String(Date.now()) + "_" + Math.random().toString(36).slice(2);
    }

    function isDarkTheme() {
        var root = document.documentElement;
        if (root) {
            var dt = root.getAttribute("data-theme");
            if (dt === "dark") return true;
            if (dt === "light") return false;
            if (root.classList.contains("w-theme-dark")) return true;
            if (root.classList.contains("w-theme-light")) return false;
        }
        if (document.body && document.body.classList.contains("w-theme-dark")) return true;
        if (typeof window.matchMedia === "function") {
            return window.matchMedia("(prefers-color-scheme: dark)").matches;
        }
        return false;
    }

    function normalizeBaseUrl(url, fallback) {
        var raw = typeof url === "string" && url.trim() ? url.trim() : fallback;
        return raw.endsWith("/") ? raw : (raw + "/");
    }

    function loadAce(aceBaseUrl) {
        var base = normalizeBaseUrl(aceBaseUrl, discoverDefaultAceBase());
        if (window.ace && typeof window.ace.edit === "function") {
            configureAcePaths(window.ace, base);
            return Promise.resolve(window.ace);
        }
        if (aceLoadPromise) return aceLoadPromise;

        aceLoadPromise = new Promise(function (resolve) {
            var script = document.createElement("script");
            script.src = base + "ace.js";
            script.async = true;
            script.onload = function () {
                if (window.ace && typeof window.ace.edit === "function") {
                    configureAcePaths(window.ace, base);
                    resolve(window.ace);
                } else {
                    aceLoadPromise = null;
                    resolve(null);
                }
            };
            script.onerror = function () {
                aceLoadPromise = null;
                resolve(null);
            };
            document.head.appendChild(script);
        });
        return aceLoadPromise;
    }

    function configureAcePaths(aceObj, base) {
        if (!aceObj || !aceObj.config || typeof aceObj.config.set !== "function") return;
        var trimmed = base.replace(/\/+$/, "");
        aceObj.config.set("basePath", trimmed);
        aceObj.config.set("modePath", trimmed);
        aceObj.config.set("themePath", trimmed);
        aceObj.config.set("workerPath", trimmed);
    }

    function getAceModeForLanguage(lang) {
        var key = String(lang || "").toLowerCase();
        if (key === "python") return "ace/mode/python";
        if (key === "javascript") return "ace/mode/javascript";
        if (key === "html") return "ace/mode/html";
        if (key === "css") return "ace/mode/css";
        return "ace/mode/text";
    }

    function getAceThemeName() {
        return isDarkTheme() ? "ace/theme/github_dark" : "ace/theme/github_light_default";
    }

    function destroySandbox(kind) {
        var inst = sandboxInstances[kind];
        sandboxInstances[kind] = null;
        sandboxPromises[kind] = null;
        if (kind === "py") pyBooted = false;
        if (inst) {
            try { inst.port.close(); } catch (_) {}
            try {
                inst.iframe.src = "about:blank";
                inst.iframe.remove();
            } catch (_) {}
        }
    }

    function ensureSandbox(kind, sandboxUrl) {
        if (sandboxInstances[kind] && sandboxInstances[kind].iframe.isConnected) {
            return Promise.resolve(sandboxInstances[kind]);
        }
        if (sandboxPromises[kind]) return sandboxPromises[kind];

        var targetUrl = sandboxUrl || (kind === "py" ? DEFAULT_SANDBOX_PY : DEFAULT_SANDBOX_JS);
        var promise = new Promise(function (resolve, reject) {
            var iframe = document.createElement("iframe");
            iframe.className = "cb-cr-sandbox-host";
            iframe.setAttribute("aria-hidden", "true");
            iframe.setAttribute("tabindex", "-1");
            // 先锁定沙箱属性与 referrer，再写入 src
            iframe.setAttribute("sandbox", "allow-scripts");
            iframe.setAttribute("referrerpolicy", "no-referrer");

            var settled = false;
            var handshakeSent = false;
            function cleanupBootstrapListener() {
                window.removeEventListener("message", onBootstrapReady);
            }
            function sendHandshake() {
                if (settled || handshakeSent) return;
                if (!iframe.contentWindow) {
                    settled = true;
                    cleanupBootstrapListener();
                    window.clearTimeout(handshakeTimer);
                    sandboxPromises[kind] = null;
                    reject(new Error("无法访问沙箱隔离窗口。"));
                    return;
                }
                handshakeSent = true;
                var channel = new MessageChannel();
                channel.port1.onmessage = function (ev) {
                    var d = ev.data || {};
                    if (!settled && d.kind === "handshake_ok") {
                        settled = true;
                        cleanupBootstrapListener();
                        window.clearTimeout(handshakeTimer);
                        var instance = { iframe: iframe, port: channel.port1, kind: kind };
                        sandboxInstances[kind] = instance;
                        resolve(instance);
                    }
                };
                channel.port1.start();
                iframe.contentWindow.postMessage(
                    { type: "cb_code_runner_handshake" },
                    "*",
                    [channel.port2]
                );
            }
            function onBootstrapReady(ev) {
                if (settled) return;
                if (ev.source !== iframe.contentWindow) return;
                var d = ev.data;
                if (d && d.type === "cb_code_runner_bootstrap_ready") {
                    sendHandshake();
                }
            }
            window.addEventListener("message", onBootstrapReady);
            var handshakeTimer = window.setTimeout(function () {
                if (settled) return;
                settled = true;
                cleanupBootstrapListener();
                try { iframe.remove(); } catch (_) {}
                sandboxPromises[kind] = null;
                reject(new Error("沙箱初始化超时，请检查本地静态服务或浏览器隐私拦截设置。"));
            }, 10000);

            iframe.addEventListener("load", function () {
                sendHandshake();
            });

            iframe.addEventListener("error", function () {
                if (settled) return;
                settled = true;
                cleanupBootstrapListener();
                window.clearTimeout(handshakeTimer);
                try { iframe.remove(); } catch (_) {}
                sandboxPromises[kind] = null;
                reject(new Error("沙箱引导页加载失败。"));
            });

            iframe.src = targetUrl;
            document.body.appendChild(iframe);
        });

        sandboxPromises[kind] = promise;
        return promise;
    }

    function stopActiveWorker(reason) {
        if (!activeWorkerSession) return false;
        var session = activeWorkerSession;
        activeWorkerSession = null;
        session.cancel(reason || "stopped");
        return true;
    }

    function stopAllHtml(reason) {
        if (!activeHtmlSessions.length) return false;
        var list = activeHtmlSessions.slice();
        activeHtmlSessions = [];
        for (var i = 0; i < list.length; i += 1) {
            list[i].cancel(reason || "stopped");
        }
        return true;
    }

    function stopAllSessions(reason) {
        var stoppedWorker = stopActiveWorker(reason);
        var stoppedHtml = stopAllHtml(reason);
        return stoppedWorker || stoppedHtml;
    }

    function buildHtmlPreviewDocument(userHtml, token) {
        var safeToken = JSON.stringify(token);
        var bridgeScript =
            "<script>(function(){" +
            '"use strict";' +
            "var T=" + safeToken + ";" +
            "var sentLines=0,sentBytes=0,capped=false;" +
            "function fmtOne(v){if(typeof v==='string')return v;if(v instanceof Error)return v.stack||v.message;if(typeof v==='undefined')return 'undefined';try{return JSON.stringify(v);}catch(_){return String(v);}}" +
            "function send(k,t){if(capped)return;var s=String(t==null?'':t);sentLines+=1;sentBytes+=s.length*2;if(sentLines>1000||sentBytes>65536){capped=true;try{parent.postMessage({token:T,kind:'truncated',text:'HTML 控制台输出达到上限，已自动截断。'},'*');}catch(_){}return;}try{parent.postMessage({token:T,kind:k,text:s},'*');}catch(_){}}" +
            "['log','info','debug','dir'].forEach(function(m){var orig=console[m];console[m]=function(){var a=Array.prototype.map.call(arguments,fmtOne).join(' ');send('stdout',a);if(orig)try{orig.apply(console,arguments);}catch(_){}};});" +
            "['warn','error'].forEach(function(m){var orig=console[m];console[m]=function(){var a=Array.prototype.map.call(arguments,fmtOne).join(' ');send('stderr',a);if(orig)try{orig.apply(console,arguments);}catch(_){}};});" +
            "window.addEventListener('error',function(e){send('error',(e&&e.message)?e.message:'HTML 脚本运行错误');});" +
            "window.addEventListener('unhandledrejection',function(e){var r=e&&e.reason;send('error',r&&r.message?r.message:String(r));});" +
            "if(document.currentScript)document.currentScript.remove();" +
            "})();<\/script>";
        // 标准文档声明置顶避免怪异模式，紧接不可放宽的 CSP 元标签与一次性桥接脚本
        return "<!DOCTYPE html>" + HTML_PREVIEW_CSP + bridgeScript + String(userHtml || "");
    }

    function runHtmlSession(opts) {
        var host = opts.previewHost;
        var onEvent = typeof opts.onEvent === "function" ? opts.onEvent : function () {};
        if (!host) {
            onEvent({ kind: "error", text: "HTML 预览容器缺失。" });
            onEvent({ kind: "done", runMs: 0 });
            return { cancel: function () {} };
        }

        clearHtmlPreview(host);
        var token = randomToken();
        var t0 = performance.now();
        var iframe = document.createElement("iframe");
        iframe.className = "cb-cr-html-frame";
        iframe.setAttribute("title", opts.title || "HTML 实时预览");
        iframe.setAttribute("sandbox", "allow-scripts");
        iframe.setAttribute("referrerpolicy", "no-referrer");

        var outBytes = 0;
        var outLines = 0;
        var truncated = false;
        var alive = true;

        function onMessage(ev) {
            if (!alive) return;
            if (ev.source !== iframe.contentWindow) return;
            var d = ev.data;
            if (!d || d.token !== token) return;
            if (d.kind === "truncated") {
                if (!truncated) {
                    truncated = true;
                    onEvent({ kind: "truncated", text: String(d.text || "输出已截断").slice(0, 200) });
                }
                return;
            }
            if (d.kind === "stdout" || d.kind === "stderr" || d.kind === "error") {
                if (truncated) return;
                var txt = String(d.text == null ? "" : d.text);
                outLines += txt ? txt.split("\n").length : 1;
                outBytes += txt.length * 2;
                if (outBytes > LIMITS.maxOutputBytes || outLines > LIMITS.maxOutputLines) {
                    truncated = true;
                    onEvent({ kind: "truncated", text: "HTML 控制台输出超过上限，已截断。" });
                    return;
                }
                onEvent({ kind: d.kind, text: txt });
            }
        }

        window.addEventListener("message", onMessage);
        iframe.addEventListener("load", function () {
            if (!alive) return;
            onEvent({ kind: "html_ready", runMs: Math.round(performance.now() - t0) });
        });
        iframe.srcdoc = buildHtmlPreviewDocument(opts.code, token);
        host.appendChild(iframe);

        var session = {
            runId: opts.runId,
            owner: opts.owner || null,
            previewHost: host,
            cancel: function (reason) {
                if (!alive) return;
                alive = false;
                window.removeEventListener("message", onMessage);
                clearHtmlPreview(host);
                if (reason === "stopped") {
                    onEvent({ kind: "stopped", text: "已停止 HTML 预览并释放沙箱。" });
                } else if (reason === "evicted") {
                    onEvent({ kind: "stopped", text: "页面上同时打开的 HTML 预览超过上限，已自动释放较早的沙箱预览。" });
                }
            }
        };
        return session;
    }

    function clearHtmlPreview(host) {
        if (!host) return;
        var frames = host.querySelectorAll("iframe");
        for (var i = 0; i < frames.length; i += 1) {
            frames[i].removeAttribute("srcdoc");
            frames[i].src = "about:blank";
            frames[i].remove();
        }
        host.textContent = "";
    }

    function runWorkerSession(opts) {
        var isPy = opts.language === "python";
        var sandboxKind = isPy ? "py" : "js";
        var sandboxUrl = isPy ? opts.sandboxPyUrl : opts.sandboxJsUrl;
        var onEvent = typeof opts.onEvent === "function" ? opts.onEvent : function () {};
        var runId = opts.runId;

        var alive = true;
        var portRef = null;
        var portHandler = null;
        var timer = null;
        var outBytes = 0;
        var outLines = 0;
        var truncated = false;

        function cleanupListeners() {
            if (timer !== null) {
                window.clearTimeout(timer);
                timer = null;
            }
            if (portRef && portHandler) {
                portRef.removeEventListener("message", portHandler);
                portHandler = null;
            }
        }

        function armTimer(ms, label) {
            if (timer !== null) window.clearTimeout(timer);
            timer = window.setTimeout(function () {
                if (!alive) return;
                alive = false;
                cleanupListeners();
                if (activeWorkerSession && activeWorkerSession.runId === runId) {
                    activeWorkerSession = null;
                }
                if (portRef) {
                    try {
                        portRef.postMessage({
                            type: isPy ? "stop_python" : "stop_js",
                            runId: runId
                        });
                    } catch (_) {}
                }
                if (isPy) pyBooted = false;
                onEvent({ kind: "timeout", text: label });
            }, ms);
        }

        var session = {
            runId: runId,
            owner: opts.owner || null,
            cancel: function (reason) {
                if (!alive) return;
                alive = false;
                cleanupListeners();
                if (portRef) {
                    try {
                        portRef.postMessage({
                            type: isPy ? "stop_python" : "stop_js",
                            runId: runId
                        });
                    } catch (_) {}
                }
                if (isPy) pyBooted = false;
                if (reason === "stopped") {
                    onEvent({ kind: "stopped", text: "已手动停止执行。" });
                } else if (reason === "superseded") {
                    onEvent({ kind: "stopped", text: "页面上启动了其他代码块的运行，当前执行已自动停止。" });
                }
            }
        };

        onEvent({
            kind: "status",
            status: isPy && !pyBooted ? "loading" : "running",
            text: isPy && !pyBooted ? "正在初始化离线 Python 3.14 运行时…" : "运行中…"
        });

        ensureSandbox(sandboxKind, sandboxUrl).then(function (inst) {
            if (!alive) return;
            portRef = inst.port;
            portHandler = function (ev) {
                if (!alive) return;
                var d = ev.data || {};
                if (d.runId !== runId) return;
                if (d.kind === "py_ready") {
                    pyBooted = true;
                    onEvent({ kind: "py_ready", bootMs: d.bootMs || 0 });
                    armTimer(
                        LIMITS.pyRunTimeoutMs,
                        "执行超过 " + (LIMITS.pyRunTimeoutMs / 1000) + " 秒，已强行终止（可能存在死循环）。"
                    );
                    return;
                }
                if (d.kind === "loading") {
                    onEvent({ kind: "status", status: "loading", text: String(d.text || "正在加载运行时…") });
                } else if (d.kind === "truncated") {
                    if (!truncated) {
                        truncated = true;
                        if (isPy) pyBooted = false;
                        onEvent({ kind: "truncated", text: String(d.text || "输出已截断").slice(0, 200) });
                    }
                } else if (d.kind === "stdout" || d.kind === "stderr" || d.kind === "error") {
                    if (truncated) return;
                    var txt = String(d.text == null ? "" : d.text);
                    outLines += txt ? txt.split("\n").length : 1;
                    outBytes += txt.length * 2;
                    if (outBytes > LIMITS.maxOutputBytes || outLines > LIMITS.maxOutputLines) {
                        truncated = true;
                        onEvent({ kind: "truncated", text: "输出超过 64 KiB / 1000 行上限，已截断并终止执行。" });
                        session.cancel("truncated");
                        if (activeWorkerSession && activeWorkerSession.runId === runId) activeWorkerSession = null;
                        return;
                    }
                    onEvent({ kind: d.kind, text: txt });
                } else if (d.kind === "done") {
                    alive = false;
                    cleanupListeners();
                    if (isPy && d.workerReset) {
                        pyBooted = false;
                    }
                    if (activeWorkerSession && activeWorkerSession.runId === runId) {
                        activeWorkerSession = null;
                    }
                    onEvent({ kind: "done", runMs: d.runMs || 0, truncated: !!d.truncated });
                }
            };
            portRef.addEventListener("message", portHandler);

            if (isPy) {
                armTimer(
                    pyBooted ? LIMITS.pyRunTimeoutMs : LIMITS.pyBootTimeoutMs,
                    pyBooted
                        ? ("执行超过 " + (LIMITS.pyRunTimeoutMs / 1000) + " 秒，已强行终止（可能存在死循环）。")
                        : ("离线 Python 运行时加载超过 " + (LIMITS.pyBootTimeoutMs / 1000) + " 秒，已取消。")
                );
                portRef.postMessage({
                    type: "run_python",
                    runId: runId,
                    code: String(opts.code || ""),
                    stdin: String(opts.stdin || "")
                });
            } else {
                armTimer(
                    LIMITS.jsTimeoutMs,
                    "执行超过 " + (LIMITS.jsTimeoutMs / 1000) + " 秒，已强行终止（可能存在死循环）。"
                );
                portRef.postMessage({
                    type: "run_js",
                    runId: runId,
                    code: String(opts.code || ""),
                    stdin: String(opts.stdin || "")
                });
            }
        }).catch(function (err) {
            if (!alive) return;
            alive = false;
            cleanupListeners();
            if (activeWorkerSession && activeWorkerSession.runId === runId) {
                activeWorkerSession = null;
            }
            destroySandbox(sandboxKind);
            onEvent({ kind: "error", text: err && err.message ? err.message : "沙箱启动失败" });
            onEvent({ kind: "done", runMs: 0 });
        });

        return session;
    }

    function run(options) {
        var opts = options || {};
        var lang = String(opts.language || "").trim().toLowerCase();
        var onEvent = typeof opts.onEvent === "function" ? opts.onEvent : function () {};

        if (!RUNNABLE_LANGUAGES[lang]) {
            onEvent({ kind: "error", text: "当前语言（" + (lang || "未知") + "）暂不支持浏览器运行，仅支持 Python / JavaScript / HTML。" });
            onEvent({ kind: "done", runMs: 0 });
            return null;
        }

        var code = String(opts.code == null ? "" : opts.code);
        var stdin = String(opts.stdin == null ? "" : opts.stdin);
        if (utf8ByteLength(code) > LIMITS.maxCodeBytes) {
            onEvent({ kind: "error", text: "代码体积超过 128 KiB 运行上限，已拦截执行。" });
            onEvent({ kind: "done", runMs: 0 });
            return null;
        }
        if (utf8ByteLength(stdin) > LIMITS.maxStdinBytes) {
            onEvent({ kind: "error", text: "标准输入（stdin）超过 16 KiB 上限，请精简后再试。" });
            onEvent({ kind: "done", runMs: 0 });
            return null;
        }

        runSeq += 1;
        var runId = "run_" + String(runSeq) + "_" + randomToken().slice(0, 8);
        var runOpts = {
            runId: runId,
            language: lang,
            code: code,
            stdin: stdin,
            title: opts.title || "",
            owner: opts.owner || null,
            previewHost: opts.previewHost || null,
            sandboxJsUrl: opts.sandboxJsUrl || DEFAULT_SANDBOX_JS,
            sandboxPyUrl: opts.sandboxPyUrl || DEFAULT_SANDBOX_PY,
            onEvent: onEvent
        };

        if (lang === "html") {
            // 同宿主或同所有者重跑先静默替换；不同 HTML 块按 LRU 上限（2）独立存活，不与 Worker 互相清空
            var remaining = [];
            for (var i = 0; i < activeHtmlSessions.length; i += 1) {
                var existing = activeHtmlSessions[i];
                var sameOwner = runOpts.owner && existing.owner === runOpts.owner;
                var sameHost = runOpts.previewHost && existing.previewHost === runOpts.previewHost;
                if (sameOwner || sameHost) {
                    existing.cancel("replace");
                } else {
                    remaining.push(existing);
                }
            }
            while (remaining.length >= MAX_LIVE_HTML_SESSIONS) {
                var evicted = remaining.shift();
                evicted.cancel("evicted");
            }
            var htmlSession = runHtmlSession(runOpts);
            remaining.push(htmlSession);
            activeHtmlSessions = remaining;
        } else {
            // 每页最多保持 1 个活跃 Worker（JS/Python），避免多块争抢 CPU 与混淆输出
            if (activeWorkerSession) {
                var isSameOwner = runOpts.owner && activeWorkerSession.owner === runOpts.owner;
                stopActiveWorker(isSameOwner ? "replace" : "superseded");
            }
            activeWorkerSession = runWorkerSession(runOpts);
        }
        return runId;
    }

    function stop(ownerOrRunId, options) {
        var silent = !!(options && options.silent);
        var reason = silent ? "silent" : "stopped";
        if (ownerOrRunId === undefined || ownerOrRunId === null) {
            return stopAllSessions(reason);
        }
        var stopped = false;
        if (
            activeWorkerSession &&
            (activeWorkerSession.owner === ownerOrRunId || activeWorkerSession.runId === ownerOrRunId)
        ) {
            stopActiveWorker(reason);
            stopped = true;
        }
        if (activeHtmlSessions.length) {
            var kept = [];
            for (var i = 0; i < activeHtmlSessions.length; i += 1) {
                var hs = activeHtmlSessions[i];
                if (hs.owner === ownerOrRunId || hs.runId === ownerOrRunId) {
                    hs.cancel(reason);
                    stopped = true;
                } else {
                    kept.push(hs);
                }
            }
            activeHtmlSessions = kept;
        }
        return stopped;
    }

    window.addEventListener("pagehide", function () {
        stopAllSessions("unload");
        destroySandbox("js");
        destroySandbox("py");
    });

    window.CBCodeRunnerEngine = {
        LIMITS: LIMITS,
        isRunnableLanguage: function (lang) {
            return !!RUNNABLE_LANGUAGES[String(lang || "").trim().toLowerCase()];
        },
        isDarkTheme: isDarkTheme,
        loadAce: loadAce,
        getAceModeForLanguage: getAceModeForLanguage,
        getAceThemeName: getAceThemeName,
        run: run,
        stop: stop,
        clearHtmlPreview: clearHtmlPreview,
        destroyAll: function () {
            stopAllSessions("destroy");
            destroySandbox("js");
            destroySandbox("py");
        }
    };
})(window, document);
