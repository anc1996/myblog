/**
 * Wagtail 8.1 交互式 HTML 积木后台分栏编辑器 (admin-interactive-html-split.js)
 *
 * 设计要点：
 * 1. 首次加载绝不自动执行脚本；仅当用户主动点击「运行预览」且服务端只读校验通过后，
 *    才动态挂载 <iframe sandbox="allow-scripts" referrerpolicy="no-referrer"> 并赋值 srcdoc；
 * 2. 使用 AbortController + 递增请求序号 + 源码快照比对，彻底丢弃并发或编辑后的过期响应；
 * 3. 实时按 LF 规范化 + UTF-8 字节计数，90% 警告、超 128 KiB 报错但绝不截断用户源码；
 * 4. 同时支持初始 DOM 扫描、MutationObserver 动态积木监听/移除销毁与 Wagtail Telepath 注册；
 * 5. 工作区展开避开 Wagtail 左侧导航与顶栏，同一时间仅允许一个编辑器展开，Esc 退出并恢复焦点。
 */

(function (rootScope, factory) {
    var api = factory(
        typeof window !== "undefined" ? window : null,
        typeof document !== "undefined" ? document : null
    );
    if (typeof module === "object" && module && module.exports) {
        module.exports = api;
    }
    if (rootScope) {
        rootScope.CBAdminInteractiveHTMLSplit = api;
    }
})(typeof window !== "undefined" ? window : globalThis, function (defaultWin, defaultDoc) {
    "use strict";

    var DEFAULT_MAX_BYTES = 128 * 1024;
    var WARN_RATIO = 0.9;
    var SANDBOX_ATTR = "allow-scripts";
    var IFRAME_TITLE = "交互式 HTML 效果预览";
    var NARROW_MEDIA_QUERY = "(max-width: 960px)";
    var DETACH_GRACE_MS = 180;

    var STATUS_LABELS = Object.freeze({
        idle: "尚未校验",
        checking: "校验中",
        approved_loaded: "已审核 · 预览已加载",
        approved_stopped: "已审核 · 预览已停止",
        stale: "源码已修改 · 预览已过期",
        rejected: "未通过审核",
        over_limit: "超出 128 KiB 上限",
        request_failed: "请求失败"
    });

    var REJECTED_CODES = Object.freeze({
        empty_source: true,
        invalid_utf8: true,
        invalid_structure: true,
        unapproved_source: true
    });

    var OVER_LIMIT_CODES = Object.freeze({
        source_too_large: true,
        payload_too_large: true
    });

    var utf8Encoder = typeof TextEncoder === "function" ? new TextEncoder() : null;
    var widgetByRoot = new WeakMap();
    var expandedWidgets = new Set();

    function clamp(value, min, max) {
        return Math.min(max, Math.max(min, value));
    }

    function normalizeLineEndings(raw) {
        return String(raw == null ? "" : raw).replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    }

    function encodeUtf8ByteLength(normalized) {
        var str = String(normalized == null ? "" : normalized);
        if (utf8Encoder) {
            return utf8Encoder.encode(str).length;
        }
        var bytes = 0;
        for (var i = 0; i < str.length; i += 1) {
            var code = str.charCodeAt(i);
            if (code <= 0x7f) {
                bytes += 1;
            } else if (code <= 0x7ff) {
                bytes += 2;
            } else if (code >= 0xd800 && code <= 0xdbff && i + 1 < str.length) {
                var next = str.charCodeAt(i + 1);
                if (next >= 0xdc00 && next <= 0xdfff) {
                    bytes += 4;
                    i += 1;
                } else {
                    bytes += 3;
                }
            } else {
                bytes += 3;
            }
        }
        return bytes;
    }

    function parsePositiveMaxBytes(rawMax) {
        var parsed = Number(rawMax);
        if (!Number.isFinite(parsed) || parsed <= 0) {
            return DEFAULT_MAX_BYTES;
        }
        return Math.floor(parsed);
    }

    function formatKibValue(bytes) {
        return (bytes / 1024).toFixed(1);
    }

    function formatMaxKibValue(maxBytes) {
        var kib = maxBytes / 1024;
        return Number.isInteger(kib) ? String(kib) : kib.toFixed(1);
    }

    function computeUtf8Stats(raw, maxBytes) {
        var limit = parsePositiveMaxBytes(maxBytes);
        var normalized = normalizeLineEndings(raw);
        var lines = normalized.length ? normalized.split("\n").length : 1;
        var bytes = encodeUtf8ByteLength(normalized);
        var ratio = bytes / limit;
        var limitLevel = "normal";
        // 用整数乘法判断是否达到 90% 阈值，避免浮点误差
        if (bytes > limit) {
            limitLevel = "over";
        } else if (bytes * 10 >= limit * 9) {
            limitLevel = "warn";
        }
        var kibText = formatKibValue(bytes);
        var maxKibText = formatMaxKibValue(limit);
        return {
            normalized: normalized,
            lines: lines,
            bytes: bytes,
            maxBytes: limit,
            ratio: ratio,
            limitLevel: limitLevel,
            kibText: kibText,
            maxKibText: maxKibText,
            summaryText: lines + " 行 · " + kibText + " / " + maxKibText + " KiB"
        };
    }

    function validateLocalBeforeRequest(raw, maxBytes, previewUrl) {
        var stats = computeUtf8Stats(raw, maxBytes);
        if (!stats.normalized.length) {
            return {
                ok: false,
                state: "rejected",
                code: "empty_source",
                title: "未通过审核校验，未挂载沙箱",
                message: "请输入经过审核的完整 HTML 文档。",
                stats: stats
            };
        }
        if (stats.limitLevel === "over") {
            return {
                ok: false,
                state: "over_limit",
                code: "source_too_large",
                title: "源码超出 128 KiB 上限，未挂载沙箱",
                message:
                    "HTML 源码不能超过 " +
                    stats.maxKibText +
                    " KiB（当前约 " +
                    stats.kibText +
                    " KiB）。编辑器已完整保留源码，请精简后再试。",
                stats: stats
            };
        }
        if (arguments.length >= 3 && !String(previewUrl || "").trim()) {
            return {
                ok: false,
                state: "request_failed",
                code: "missing_preview_url",
                title: "预览请求失败，未挂载沙箱",
                message: "未配置后台预览校验接口地址。",
                stats: stats
            };
        }
        return {
            ok: true,
            stats: stats
        };
    }

    function resolveStatusState(ctx) {
        var info = ctx || {};
        var stats = info.stats || null;
        var phase = info.phase || "idle";

        if (stats && stats.limitLevel === "over") {
            return { state: "over_limit", label: STATUS_LABELS.over_limit };
        }
        if (phase === "checking") {
            return { state: "checking", label: STATUS_LABELS.checking };
        }
        if (phase === "rejected") {
            return { state: "rejected", label: STATUS_LABELS.rejected };
        }
        if (phase === "request_failed") {
            return { state: "request_failed", label: STATUS_LABELS.request_failed };
        }
        if (info.hasMountedFrame) {
            if (info.isSourceSameAsApproved) {
                return { state: "approved_loaded", label: STATUS_LABELS.approved_loaded };
            }
            return { state: "stale", label: STATUS_LABELS.stale };
        }
        if (phase === "stopped") {
            if (info.isSourceSameAsApproved) {
                return { state: "approved_stopped", label: STATUS_LABELS.approved_stopped };
            }
            if (info.hasValidatedOnce) {
                return { state: "stale", label: STATUS_LABELS.stale };
            }
            return { state: "idle", label: STATUS_LABELS.idle };
        }
        if (phase === "edited") {
            if (info.hasValidatedOnce && !info.isSourceSameAsApproved) {
                return { state: "stale", label: STATUS_LABELS.stale };
            }
            return { state: "idle", label: STATUS_LABELS.idle };
        }
        return { state: "idle", label: STATUS_LABELS.idle };
    }

    function classifyPreviewResponse(httpStatus, httpOk, payload, fallbackStats) {
        var stats = fallbackStats || computeUtf8Stats("");
        var body = payload && typeof payload === "object" ? payload : null;
        var reportedBytes =
            body && typeof body.size_bytes === "number" && Number.isFinite(body.size_bytes)
                ? body.size_bytes
                : stats.bytes;
        var reportedMax =
            body && typeof body.max_bytes === "number" && Number.isFinite(body.max_bytes)
                ? body.max_bytes
                : stats.maxBytes;

        if (
            httpOk &&
            body &&
            body.ok === true &&
            body.approved === true &&
            typeof body.frame_document === "string" &&
            body.frame_document.length > 0
        ) {
            return {
                ok: true,
                state: "approved_loaded",
                frameDocument: body.frame_document,
                sizeBytes: reportedBytes,
                maxBytes: reportedMax
            };
        }

        if (body && body.ok === false) {
            var code = typeof body.code === "string" && body.code ? body.code : "validation_failed";
            var message =
                typeof body.message === "string" && body.message
                    ? body.message
                    : "服务端审核校验未通过。";
            if (httpStatus === 413 || OVER_LIMIT_CODES[code]) {
                return {
                    ok: false,
                    state: "over_limit",
                    code: code,
                    title: "源码超出 128 KiB 上限，未挂载沙箱",
                    message: message,
                    sizeBytes: reportedBytes,
                    maxBytes: reportedMax
                };
            }
            if (httpStatus === 422 || REJECTED_CODES[code]) {
                return {
                    ok: false,
                    state: "rejected",
                    code: code,
                    title: "未通过审核校验，未挂载沙箱",
                    message: message,
                    sizeBytes: reportedBytes,
                    maxBytes: reportedMax
                };
            }
            return {
                ok: false,
                state: "request_failed",
                code: code,
                title: "预览请求被拒绝或失败，未挂载沙箱",
                message: message,
                sizeBytes: reportedBytes,
                maxBytes: reportedMax
            };
        }

        return {
            ok: false,
            state: "request_failed",
            code: httpStatus ? "http_" + httpStatus : "invalid_response",
            title: "预览校验请求失败，未挂载沙箱",
            message: httpStatus
                ? "服务端返回异常响应（HTTP " + httpStatus + "），请刷新页面或检查后台服务状态后重试。"
                : "服务端返回了无法识别的响应格式，未挂载沙箱预览。",
            sizeBytes: reportedBytes,
            maxBytes: reportedMax
        };
    }

    function getCsrfToken(root, doc) {
        var targetDoc = doc || defaultDoc;
        var form = root && typeof root.closest === "function" ? root.closest("form") : null;
        var inp =
            (form && form.querySelector('input[name="csrfmiddlewaretoken"]')) ||
            (targetDoc && targetDoc.querySelector('input[name="csrfmiddlewaretoken"]'));
        if (inp && inp.value) {
            return String(inp.value);
        }
        var cookieStr = targetDoc && typeof targetDoc.cookie === "string" ? targetDoc.cookie : "";
        var match = cookieStr.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    function createSandboxIframe(doc, frameDocument, title) {
        var targetDoc = doc || defaultDoc;
        var iframe = targetDoc.createElement("iframe");
        iframe.className = "cb-ih-preview-frame";
        // 安全红线：仅允许 allow-scripts，严禁添加 allow-same-origin
        iframe.setAttribute("sandbox", SANDBOX_ATTR);
        iframe.setAttribute("referrerpolicy", "no-referrer");
        iframe.setAttribute("title", title || IFRAME_TITLE);
        iframe.srcdoc = String(frameDocument || "");
        return iframe;
    }

    function getExpandedWorkspaceBounds(win, doc) {
        var targetWin = win || defaultWin;
        var targetDoc = doc || defaultDoc;
        var vw =
            (targetWin && targetWin.innerWidth) ||
            (targetDoc && targetDoc.documentElement && targetDoc.documentElement.clientWidth) ||
            0;
        var vh =
            (targetWin && targetWin.innerHeight) ||
            (targetDoc && targetDoc.documentElement && targetDoc.documentElement.clientHeight) ||
            0;
        var main = targetDoc && targetDoc.getElementById ? targetDoc.getElementById("main") : null;
        if (!main || typeof main.getBoundingClientRect !== "function") {
            return { top: 0, left: 0, width: vw, height: vh };
        }
        var mainRect = main.getBoundingClientRect();
        var left = Math.max(0, Math.min(Math.round(mainRect.left), vw));
        var right = Math.max(left, Math.min(Math.round(mainRect.right), vw));
        var top = Math.max(0, Math.min(Math.round(mainRect.top), vh));
        var header = main.querySelector ? main.querySelector(".w-slim-header") : null;
        if (header && typeof header.getBoundingClientRect === "function") {
            var hRect = header.getBoundingClientRect();
            if (hRect.height > 0 && hRect.bottom > top && hRect.top < vh) {
                top = Math.max(top, Math.min(Math.round(hRect.bottom), vh));
            }
        }
        return {
            top: top,
            left: left,
            width: Math.max(0, right - left),
            height: Math.max(0, vh - top)
        };
    }

    function copyTextOfflineSafe(text, root, win, doc) {
        var nav = win && win.navigator ? win.navigator : null;
        if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
            return nav.clipboard.writeText(text).then(
                function () {
                    return true;
                },
                function () {
                    return fallbackCopyText(text, root, doc);
                }
            );
        }
        return Promise.resolve(fallbackCopyText(text, root, doc));
    }

    function fallbackCopyText(text, root, doc) {
        if (!doc || !doc.createElement) return false;
        var host = root || doc.body;
        if (!host || !host.appendChild) return false;
        var helper = doc.createElement("textarea");
        helper.className = "cb-ih-copy-helper";
        helper.setAttribute("readonly", "readonly");
        helper.setAttribute("aria-hidden", "true");
        helper.value = text;
        host.appendChild(helper);
        helper.focus();
        if (typeof helper.select === "function") {
            helper.select();
        }
        var copied = false;
        try {
            copied = Boolean(typeof doc.execCommand === "function" && doc.execCommand("copy"));
        } catch (_err) {
            copied = false;
        }
        if (helper.parentNode) {
            helper.parentNode.removeChild(helper);
        }
        return copied;
    }

    function findTextareaForRoot(root, name) {
        if (name) {
            var byName = root.querySelector('textarea[name="' + name + '"]');
            if (byName) return byName;
        }
        return root.querySelector("textarea[data-cb-admin-ih-input]") || root.querySelector("textarea");
    }

    class BoundInteractiveHTMLSplitWidget {
        constructor(root, name, parentCapabilities, options) {
            var opts = options || {};
            this.win = opts.window || defaultWin;
            this.doc = opts.document || defaultDoc;
            this.fetchFn =
                opts.fetch ||
                (this.win && typeof this.win.fetch === "function" ? this.win.fetch.bind(this.win) : null);
            this.AbortControllerCtor =
                opts.AbortController ||
                (this.win && typeof this.win.AbortController === "function"
                    ? this.win.AbortController
                    : typeof AbortController === "function"
                        ? AbortController
                        : null);

            this.root = root;
            this.input = findTextareaForRoot(root, name);
            if (!this.input) {
                throw new Error('No textarea found for InteractiveHTMLSplitWidget ("' + (name || "") + '")');
            }

            this.input.spellcheck = false;
            this.input.setAttribute("wrap", "off");

            this.idForLabel = this.input.id || "";
            this.parentCapabilities = parentCapabilities || new Map();
            this.maxBytes = parsePositiveMaxBytes(
                (this.input.dataset && this.input.dataset.maxBytes) ||
                    this.input.getAttribute("data-max-bytes")
            );

            this.gridEl = root.querySelector("[data-cb-ih-grid]");
            this.splitterEl = root.querySelector("[data-cb-ih-splitter]");
            this.sourceWrap = root.querySelector("[data-cb-ih-source-wrap]");
            this.gutterEl = root.querySelector("[data-cb-ih-gutter]");

            this.copyBtn = root.querySelector("[data-cb-ih-copy]");
            this.copyLabelEl = root.querySelector("[data-cb-ih-copy-label]");
            this.wrapBtn = root.querySelector("[data-cb-ih-wrap]");
            this.runBtn = root.querySelector("[data-cb-ih-run]");
            this.emptyRunBtn = root.querySelector("[data-cb-ih-empty-run]");
            this.rerunBtn = root.querySelector("[data-cb-ih-rerun]");
            this.stopBtn = root.querySelector("[data-cb-ih-stop]");
            this.expandBtn = root.querySelector("[data-cb-ih-expand]");
            this.expandIconEl = root.querySelector("[data-cb-ih-expand-icon]");
            this.collapseIconEl = root.querySelector("[data-cb-ih-collapse-icon]");
            this.expandLabelEl = root.querySelector("[data-cb-ih-expand-label]");

            this.desktopViewBtns = Array.prototype.slice.call(root.querySelectorAll("[data-cb-ih-view]"));
            this.mobilePaneBtns = Array.prototype.slice.call(root.querySelectorAll("[data-cb-ih-mobile-pane]"));

            this.staleBar = root.querySelector("[data-cb-ih-stale-bar]");
            this.errorPanel = root.querySelector("[data-cb-ih-error-panel]");
            this.errorTitleEl = root.querySelector("[data-cb-ih-error-title]");
            this.errorDescEl = root.querySelector("[data-cb-ih-error-desc]");
            this.errorBytesEl = root.querySelector("[data-cb-ih-error-bytes]");
            this.errorCodeEl = root.querySelector("[data-cb-ih-error-code]");

            this.emptyState = root.querySelector("[data-cb-ih-empty-state]");
            this.emptyTitleEl = root.querySelector("[data-cb-ih-empty-title]");
            this.emptyDescEl = root.querySelector("[data-cb-ih-empty-desc]");
            this.frameStage = root.querySelector("[data-cb-ih-frame-stage]");

            this.statsEl = root.querySelector("[data-cb-ih-stats]");
            this.statsHintEl = root.querySelector("[data-cb-ih-stats-hint]");
            this.statusPillEl = root.querySelector("[data-cb-ih-status-pill]");
            this.statusTextEl = root.querySelector("[data-cb-ih-status-text]");

            this.destroyed = false;
            this.latestReqId = 0;
            this.abortController = null;
            this.mountedFrame = null;
            this.lastApprovedNormalized = null;
            this.hasValidatedOnce = false;
            this.isWrapped = false;
            this.isPreviewOnly = false;
            this.isExpanded = false;
            this.leftRatioPct = 46;
            this.copyTimer = null;
            this.detachTimer = null;
            this.layoutRaf = null;
            this._lastGutterLines = 0;
            this._splitDrag = { active: false, pointerId: null };

            widgetByRoot.set(this.root, this);
            if (this.root.setAttribute) {
                this.root.setAttribute("data-cb-ih-initialized", "true");
            }

            this._bindEvents();
            this._resetToInitialIdleState();
        }

        _isRootConnected() {
            return this.root && (this.root.isConnected !== false);
        }

        _isNarrowViewport() {
            if (this.win && typeof this.win.matchMedia === "function") {
                return this.win.matchMedia(NARROW_MEDIA_QUERY).matches;
            }
            return false;
        }

        _getPreviewUrl() {
            return (
                (this.input.dataset && this.input.dataset.previewUrl) ||
                this.input.getAttribute("data-preview-url") ||
                ""
            );
        }

        _abortPendingRequest() {
            if (this.abortController) {
                try {
                    this.abortController.abort();
                } catch (_err) {}
                this.abortController = null;
            }
            if (this.root && this.root.removeAttribute) {
                this.root.removeAttribute("aria-busy");
            }
        }

        _destroySandboxIframe() {
            if (this.frameStage) {
                while (this.frameStage.firstChild) {
                    var child = this.frameStage.firstChild;
                    if (child && child.tagName === "IFRAME" && typeof child.removeAttribute === "function") {
                        try {
                            child.removeAttribute("srcdoc");
                        } catch (_err) {}
                    }
                    this.frameStage.removeChild(child);
                }
                this.frameStage.hidden = true;
            }
            this.mountedFrame = null;
            if (this.stopBtn) {
                this.stopBtn.disabled = true;
            }
        }

        _setStatusBadge(statusObj) {
            var resolved = statusObj || { state: "idle", label: STATUS_LABELS.idle };
            if (this.statusPillEl) {
                this.statusPillEl.setAttribute("data-state", resolved.state);
            }
            if (this.statusTextEl) {
                this.statusTextEl.textContent = resolved.label;
            }
        }

        _updateStatsAndGutter() {
            var stats = computeUtf8Stats(this.input.value, this.maxBytes);
            if (this.statsEl) {
                this.statsEl.textContent = stats.summaryText;
                this.statsEl.setAttribute("data-limit-level", stats.limitLevel);
            }
            if (this.statsHintEl) {
                if (stats.limitLevel === "over") {
                    this.statsHintEl.hidden = false;
                    this.statsHintEl.setAttribute("data-limit-level", "over");
                    this.statsHintEl.textContent = "超出上限（保留完整源码不截断）";
                } else if (stats.limitLevel === "warn") {
                    this.statsHintEl.hidden = false;
                    this.statsHintEl.setAttribute("data-limit-level", "warn");
                    this.statsHintEl.textContent = "接近 " + stats.maxKibText + " KiB 上限";
                } else {
                    this.statsHintEl.hidden = true;
                    this.statsHintEl.removeAttribute("data-limit-level");
                    this.statsHintEl.textContent = "";
                }
            }
            if (this.gutterEl) {
                if (stats.lines !== this._lastGutterLines) {
                    var nums = new Array(stats.lines);
                    for (var i = 0; i < stats.lines; i += 1) {
                        nums[i] = String(i + 1);
                    }
                    this.gutterEl.textContent = nums.join("\n");
                    this._lastGutterLines = stats.lines;
                }
                this.gutterEl.scrollTop = this.input.scrollTop || 0;
            }
            return stats;
        }

        _showEmptyGuide(title, desc) {
            if (this.errorPanel) this.errorPanel.hidden = true;
            if (this.staleBar) this.staleBar.hidden = true;
            if (this.frameStage) this.frameStage.hidden = true;
            if (this.emptyTitleEl && title) this.emptyTitleEl.textContent = title;
            if (this.emptyDescEl && desc) this.emptyDescEl.textContent = desc;
            if (this.emptyState) this.emptyState.hidden = false;
        }

        _showErrorPanel(errInfo, fallbackStats) {
            this._destroySandboxIframe();
            if (this.emptyState) this.emptyState.hidden = true;
            if (this.staleBar) this.staleBar.hidden = true;

            var bytes =
                typeof errInfo.sizeBytes === "number"
                    ? errInfo.sizeBytes
                    : fallbackStats
                        ? fallbackStats.bytes
                        : 0;
            var maxBytes =
                typeof errInfo.maxBytes === "number"
                    ? errInfo.maxBytes
                    : fallbackStats
                        ? fallbackStats.maxBytes
                        : this.maxBytes;

            if (this.errorTitleEl) {
                this.errorTitleEl.textContent = errInfo.title || "未通过审核校验，未挂载沙箱";
            }
            if (this.errorDescEl) {
                this.errorDescEl.textContent = errInfo.message || "服务端审核校验未通过。";
            }
            if (this.errorBytesEl) {
                this.errorBytesEl.textContent =
                    formatKibValue(bytes) + " / " + formatMaxKibValue(maxBytes) + " KiB";
            }
            if (this.errorCodeEl) {
                this.errorCodeEl.textContent = errInfo.code || "—";
            }
            if (this.errorPanel) {
                this.errorPanel.hidden = false;
            }
        }

        _resetToInitialIdleState() {
            this._abortPendingRequest();
            this.latestReqId += 1;
            this._destroySandboxIframe();
            this.lastApprovedNormalized = null;
            this.hasValidatedOnce = false;

            var stats = this._updateStatsAndGutter();
            this._showEmptyGuide(
                "预览尚未运行",
                "首次加载不会自动执行脚本。点击「运行预览」将经服务端只读审核校验（换行统一 LF、UTF-8 不超 128 KiB、完整文档结构且命中审核白名单），通过后在隔离沙箱中加载交互效果。"
            );
            this._setStatusBadge(
                resolveStatusState({
                    phase: "idle",
                    stats: stats,
                    hasMountedFrame: false,
                    hasValidatedOnce: false,
                    isSourceSameAsApproved: false
                })
            );
        }

        setDesktopView(mode) {
            this.isPreviewOnly = mode === "preview";
            this.root.classList.toggle("is-preview-only", this.isPreviewOnly);
            var self = this;
            this.desktopViewBtns.forEach(function (btn) {
                var active = btn.getAttribute("data-cb-ih-view") === (self.isPreviewOnly ? "preview" : "split");
                btn.classList.toggle("is-active", active);
                btn.setAttribute("aria-pressed", String(active));
            });
        }

        setMobilePane(pane) {
            var target = pane === "preview" ? "preview" : "source";
            this.root.setAttribute("data-mobile-pane", target);
            this.mobilePaneBtns.forEach(function (btn) {
                var active = btn.getAttribute("data-cb-ih-mobile-pane") === target;
                btn.classList.toggle("is-active", active);
                btn.setAttribute("aria-pressed", String(active));
            });
        }

        toggleWrap() {
            this.isWrapped = !this.isWrapped;
            if (this.sourceWrap) {
                this.sourceWrap.classList.toggle("is-wrapped", this.isWrapped);
            }
            this.input.setAttribute("wrap", this.isWrapped ? "soft" : "off");
            if (this.wrapBtn) {
                this.wrapBtn.setAttribute("aria-pressed", String(this.isWrapped));
            }
            if (!this.isWrapped && this.gutterEl) {
                this.gutterEl.scrollTop = this.input.scrollTop || 0;
            }
        }

        handleSourceEdited() {
            if (this.destroyed) return;
            // 源码发生变更时立即取消在途请求并递增序号，防止过期响应回填预览
            this._abortPendingRequest();
            this.latestReqId += 1;

            var stats = this._updateStatsAndGutter();
            var isSameAsApproved =
                this.lastApprovedNormalized !== null &&
                stats.normalized === this.lastApprovedNormalized;

            if (this.mountedFrame) {
                if (this.staleBar) {
                    this.staleBar.hidden = isSameAsApproved;
                }
            } else if (this.staleBar) {
                this.staleBar.hidden = true;
            }

            this._setStatusBadge(
                resolveStatusState({
                    phase: "edited",
                    stats: stats,
                    hasMountedFrame: Boolean(this.mountedFrame),
                    hasValidatedOnce: this.hasValidatedOnce,
                    isSourceSameAsApproved: isSameAsApproved
                })
            );
        }

        runPreview() {
            if (this.destroyed) return Promise.resolve(null);

            this._abortPendingRequest();
            var reqId = ++this.latestReqId;
            var rawSnapshot = this.input.value || "";
            var previewUrl = this._getPreviewUrl();
            var localCheck = validateLocalBeforeRequest(rawSnapshot, this.maxBytes, previewUrl);

            this.hasValidatedOnce = true;

            if (!localCheck.ok) {
                this._showErrorPanel(
                    {
                        title: localCheck.title,
                        message: localCheck.message,
                        code: localCheck.code,
                        sizeBytes: localCheck.stats.bytes,
                        maxBytes: localCheck.stats.maxBytes
                    },
                    localCheck.stats
                );
                this._setStatusBadge(
                    resolveStatusState({
                        phase: localCheck.state,
                        stats: localCheck.stats,
                        hasMountedFrame: false,
                        hasValidatedOnce: true,
                        isSourceSameAsApproved: false
                    })
                );
                if (this._isNarrowViewport()) {
                    this.setMobilePane("preview");
                }
                return Promise.resolve({ ok: false, state: localCheck.state, code: localCheck.code });
            }

            if (typeof this.fetchFn !== "function") {
                var noFetchErr = {
                    title: "预览校验请求失败，未挂载沙箱",
                    message: "当前浏览器环境不支持 fetch 请求。",
                    code: "fetch_unavailable",
                    sizeBytes: localCheck.stats.bytes,
                    maxBytes: localCheck.stats.maxBytes
                };
                this._showErrorPanel(noFetchErr, localCheck.stats);
                this._setStatusBadge({ state: "request_failed", label: STATUS_LABELS.request_failed });
                return Promise.resolve({ ok: false, state: "request_failed", code: "fetch_unavailable" });
            }

            var normalizedSnapshot = localCheck.stats.normalized;
            var controller = this.AbortControllerCtor ? new this.AbortControllerCtor() : null;
            this.abortController = controller;

            if (this.root && this.root.setAttribute) {
                this.root.setAttribute("aria-busy", "true");
            }
            this._setStatusBadge({ state: "checking", label: STATUS_LABELS.checking });

            var fetchOpts = {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(this.root, this.doc)
                },
                body: JSON.stringify({ html_source: rawSnapshot })
            };
            if (controller) {
                fetchOpts.signal = controller.signal;
            }

            var self = this;
            var fetchPromise;
            try {
                fetchPromise = Promise.resolve(this.fetchFn(previewUrl, fetchOpts));
            } catch (syncErr) {
                fetchPromise = Promise.reject(syncErr);
            }
            return fetchPromise
                .then(function (resp) {
                    var status = resp && typeof resp.status === "number" ? resp.status : 0;
                    var ok = Boolean(resp && resp.ok);
                    if (!resp || typeof resp.json !== "function") {
                        return { status: status, ok: ok, payload: null };
                    }
                    return resp.json().then(
                        function (data) {
                            return { status: status, ok: ok, payload: data };
                        },
                        function () {
                            return { status: status, ok: ok, payload: null };
                        }
                    );
                })
                .then(function (res) {
                    if (self.abortController === controller) {
                        self.abortController = null;
                    }
                    if (self.root && self.root.removeAttribute) {
                        self.root.removeAttribute("aria-busy");
                    }
                    // 竞态保护：节点已销毁/脱树、已被更新请求覆盖、或在途期间源码被修改时直接丢弃
                    if (
                        self.destroyed ||
                        reqId !== self.latestReqId ||
                        !self._isRootConnected() ||
                        normalizeLineEndings(self.input.value) !== normalizedSnapshot
                    ) {
                        return { discarded: true };
                    }

                    var classified = classifyPreviewResponse(
                        res.status,
                        res.ok,
                        res.payload,
                        localCheck.stats
                    );

                    if (classified.ok) {
                        self._destroySandboxIframe();
                        var iframe = createSandboxIframe(self.doc, classified.frameDocument, IFRAME_TITLE);
                        if (self.frameStage) {
                            self.frameStage.appendChild(iframe);
                            self.frameStage.hidden = false;
                        }
                        self.mountedFrame = iframe;
                        self.lastApprovedNormalized = normalizedSnapshot;
                        if (self.emptyState) self.emptyState.hidden = true;
                        if (self.errorPanel) self.errorPanel.hidden = true;
                        if (self.staleBar) self.staleBar.hidden = true;
                        if (self.stopBtn) self.stopBtn.disabled = false;
                        self._setStatusBadge({
                            state: "approved_loaded",
                            label: STATUS_LABELS.approved_loaded
                        });
                        if (self._isNarrowViewport()) {
                            self.setMobilePane("preview");
                        }
                        return classified;
                    }

                    self._showErrorPanel(classified, localCheck.stats);
                    self._setStatusBadge({
                        state: classified.state,
                        label: STATUS_LABELS[classified.state] || STATUS_LABELS.request_failed
                    });
                    if (self._isNarrowViewport()) {
                        self.setMobilePane("preview");
                    }
                    return classified;
                })
                .catch(function (err) {
                    if (self.abortController === controller) {
                        self.abortController = null;
                    }
                    if (self.root && self.root.removeAttribute) {
                        self.root.removeAttribute("aria-busy");
                    }
                    if (err && err.name === "AbortError") {
                        return { aborted: true };
                    }
                    if (
                        self.destroyed ||
                        reqId !== self.latestReqId ||
                        !self._isRootConnected() ||
                        normalizeLineEndings(self.input.value) !== normalizedSnapshot
                    ) {
                        return { discarded: true };
                    }
                    var failInfo = {
                        ok: false,
                        state: "request_failed",
                        code: "network_error",
                        title: "预览校验请求失败，未挂载沙箱",
                        message:
                            "无法连接后台预览校验接口：" +
                            ((err && err.message) || "网络异常或请求中断") +
                            "。",
                        sizeBytes: localCheck.stats.bytes,
                        maxBytes: localCheck.stats.maxBytes
                    };
                    self._showErrorPanel(failInfo, localCheck.stats);
                    self._setStatusBadge({
                        state: "request_failed",
                        label: STATUS_LABELS.request_failed
                    });
                    if (self._isNarrowViewport()) {
                        self.setMobilePane("preview");
                    }
                    return failInfo;
                });
        }

        stopPreview() {
            if (this.destroyed) return;
            this._abortPendingRequest();
            this.latestReqId += 1;
            this._destroySandboxIframe();

            var stats = this._updateStatsAndGutter();
            var isSameAsApproved =
                this.lastApprovedNormalized !== null &&
                stats.normalized === this.lastApprovedNormalized;

            this._showEmptyGuide(
                "预览已停止",
                "沙箱 iframe 已卸载并释放脚本与渲染资源。如需再次验证效果，请点击「运行预览」。"
            );
            this._setStatusBadge(
                resolveStatusState({
                    phase: "stopped",
                    stats: stats,
                    hasMountedFrame: false,
                    hasValidatedOnce: this.hasValidatedOnce,
                    isSourceSameAsApproved: isSameAsApproved
                })
            );
        }

        _applyExpandedBounds() {
            if (!this.isExpanded || !this.root || !this.root.style) return;
            var bounds = getExpandedWorkspaceBounds(this.win, this.doc);
            this.root.style.setProperty("--cb-ih-exp-top", bounds.top + "px");
            this.root.style.setProperty("--cb-ih-exp-left", bounds.left + "px");
            this.root.style.setProperty("--cb-ih-exp-width", bounds.width + "px");
            this.root.style.setProperty("--cb-ih-exp-height", bounds.height + "px");
        }

        _scheduleExpandedLayoutSync() {
            if (!this.isExpanded || this.destroyed) return;
            var self = this;
            if (this.win && typeof this.win.requestAnimationFrame === "function") {
                if (this.layoutRaf !== null && typeof this.win.cancelAnimationFrame === "function") {
                    this.win.cancelAnimationFrame(this.layoutRaf);
                }
                this.layoutRaf = this.win.requestAnimationFrame(function () {
                    self.layoutRaf = null;
                    self._applyExpandedBounds();
                });
            } else {
                this._applyExpandedBounds();
            }
        }

        setExpanded(enabled, restoreFocus) {
            var next = Boolean(enabled);
            if (next === this.isExpanded) return;

            // 同一时间仅允许一个交互式 HTML 编辑器处于工作区展开态
            if (next) {
                expandedWidgets.forEach(function (other) {
                    if (other !== this && other.isExpanded) {
                        other.setExpanded(false, false);
                    }
                }, this);
            }

            var selStart = this.input.selectionStart;
            var selEnd = this.input.selectionEnd;
            var savedScrollTop = this.input.scrollTop || 0;
            var savedScrollLeft = this.input.scrollLeft || 0;
            var hadFocusInTextarea = this.doc && this.doc.activeElement === this.input;

            this.isExpanded = next;
            this.root.classList.toggle("is-expanded", next);

            if (next) {
                expandedWidgets.add(this);
                this._applyExpandedBounds();
            } else {
                expandedWidgets.delete(this);
                if (this.root.style && typeof this.root.style.removeProperty === "function") {
                    this.root.style.removeProperty("--cb-ih-exp-top");
                    this.root.style.removeProperty("--cb-ih-exp-left");
                    this.root.style.removeProperty("--cb-ih-exp-width");
                    this.root.style.removeProperty("--cb-ih-exp-height");
                }
            }

            if (this.doc && this.doc.body && this.doc.body.classList) {
                this.doc.body.classList.toggle("cb-ih-expanded-active", expandedWidgets.size > 0);
            }

            if (this.expandBtn) {
                this.expandBtn.setAttribute("aria-pressed", String(next));
                this.expandBtn.setAttribute(
                    "title",
                    next ? "收起工作区（按 Esc 退出）" : "展开到 Wagtail 主工作区（按 Esc 退出）"
                );
            }
            if (this.expandIconEl) this.expandIconEl.hidden = next;
            if (this.collapseIconEl) this.collapseIconEl.hidden = !next;
            if (this.expandLabelEl) {
                this.expandLabelEl.textContent = next ? "收起" : "展开工作区";
            }

            // 保持源码光标与滚动位置不丢失
            this.input.scrollTop = savedScrollTop;
            this.input.scrollLeft = savedScrollLeft;
            if (this.gutterEl) {
                this.gutterEl.scrollTop = savedScrollTop;
            }
            if (
                typeof selStart === "number" &&
                typeof selEnd === "number" &&
                typeof this.input.setSelectionRange === "function"
            ) {
                try {
                    this.input.setSelectionRange(selStart, selEnd);
                } catch (_err) {}
            }
            if (hadFocusInTextarea && next && typeof this.input.focus === "function") {
                this.input.focus();
            } else if (!next && restoreFocus && this.expandBtn && typeof this.expandBtn.focus === "function") {
                this.expandBtn.focus();
            }
        }

        _setSplitRatio(pct) {
            var clamped = clamp(Math.round(pct), 28, 72);
            this.leftRatioPct = clamped;
            if (this.gridEl && this.gridEl.style && typeof this.gridEl.style.setProperty === "function") {
                this.gridEl.style.setProperty("--cb-ih-left-pct", clamped + "%");
            }
            if (this.splitterEl) {
                this.splitterEl.setAttribute("aria-valuenow", String(clamped));
            }
        }

        _bindEvents() {
            var self = this;

            this.input.addEventListener("input", function () {
                self.handleSourceEdited();
            });
            this.input.addEventListener("scroll", function () {
                if (self.gutterEl) {
                    self.gutterEl.scrollTop = self.input.scrollTop || 0;
                }
            });

            if (this.copyBtn) {
                this.copyBtn.addEventListener("click", function () {
                    copyTextOfflineSafe(self.input.value || "", self.root, self.win, self.doc).then(function (ok) {
                        if (!self.copyLabelEl || self.destroyed) return;
                        self.copyLabelEl.textContent = ok ? "已复制" : "复制失败";
                        if (self.copyTimer) clearTimeout(self.copyTimer);
                        self.copyTimer = setTimeout(function () {
                            self.copyTimer = null;
                            if (self.copyLabelEl && !self.destroyed) {
                                self.copyLabelEl.textContent = "复制源码";
                            }
                        }, 1800);
                    });
                });
            }

            if (this.wrapBtn) {
                this.wrapBtn.addEventListener("click", function () {
                    self.toggleWrap();
                });
            }

            if (this.runBtn) {
                this.runBtn.addEventListener("click", function () {
                    self.runPreview();
                });
            }
            if (this.emptyRunBtn) {
                this.emptyRunBtn.addEventListener("click", function () {
                    self.runPreview();
                });
            }
            if (this.rerunBtn) {
                this.rerunBtn.addEventListener("click", function () {
                    self.runPreview();
                });
            }
            if (this.stopBtn) {
                this.stopBtn.addEventListener("click", function () {
                    self.stopPreview();
                });
            }

            this.desktopViewBtns.forEach(function (btn) {
                btn.addEventListener("click", function () {
                    self.setDesktopView(btn.getAttribute("data-cb-ih-view"));
                });
            });

            this.mobilePaneBtns.forEach(function (btn) {
                btn.addEventListener("click", function () {
                    self.setMobilePane(btn.getAttribute("data-cb-ih-mobile-pane"));
                });
            });

            if (this.expandBtn) {
                this.expandBtn.addEventListener("click", function () {
                    self.setExpanded(!self.isExpanded, true);
                });
            }

            if (this.splitterEl && this.gridEl) {
                this.splitterEl.addEventListener("pointerdown", function (e) {
                    if (e.button !== 0) return;
                    self._splitDrag.active = true;
                    self._splitDrag.pointerId = e.pointerId;
                    self.splitterEl.classList.add("is-dragging");
                    self.root.classList.add("is-resizing-split");
                    if (self.splitterEl.setPointerCapture) {
                        try {
                            self.splitterEl.setPointerCapture(e.pointerId);
                        } catch (_err) {}
                    }
                });
                this.splitterEl.addEventListener("pointermove", function (e) {
                    if (!self._splitDrag.active || e.pointerId !== self._splitDrag.pointerId) return;
                    var rect = self.gridEl.getBoundingClientRect();
                    if (rect.width <= 0) return;
                    self._setSplitRatio(((e.clientX - rect.left) / rect.width) * 100);
                });
                var endSplit = function () {
                    if (!self._splitDrag.active) return;
                    self._splitDrag.active = false;
                    self._splitDrag.pointerId = null;
                    self.splitterEl.classList.remove("is-dragging");
                    self.root.classList.remove("is-resizing-split");
                };
                this.splitterEl.addEventListener("pointerup", endSplit);
                this.splitterEl.addEventListener("pointercancel", endSplit);
                this.splitterEl.addEventListener("lostpointercapture", endSplit);
                this.splitterEl.addEventListener("keydown", function (e) {
                    if (e.key === "ArrowLeft") {
                        e.preventDefault();
                        self._setSplitRatio(self.leftRatioPct - 2);
                    } else if (e.key === "ArrowRight") {
                        e.preventDefault();
                        self._setSplitRatio(self.leftRatioPct + 2);
                    }
                });
            }

            this._onDocEsc = function (e) {
                if (e.key !== "Escape" || !self.isExpanded || self.destroyed) return;
                e.preventDefault();
                self.setExpanded(false, true);
            };
            if (this.doc && typeof this.doc.addEventListener === "function") {
                this.doc.addEventListener("keydown", this._onDocEsc);
            }

            this._onWindowLayout = function () {
                self._scheduleExpandedLayoutSync();
            };
            if (this.win && typeof this.win.addEventListener === "function") {
                this.win.addEventListener("resize", this._onWindowLayout);
                this.win.addEventListener("scroll", this._onWindowLayout, { passive: true });
            }

            if (this.win && typeof this.win.ResizeObserver === "function" && this.doc) {
                this._resizeObserver = new this.win.ResizeObserver(function () {
                    self._scheduleExpandedLayoutSync();
                });
                var mainEl = this.doc.getElementById ? this.doc.getElementById("main") : null;
                if (mainEl) this._resizeObserver.observe(mainEl);
                var sidebarEl = this.doc.querySelector
                    ? this.doc.querySelector(".sidebar, #wagtail-sidebar")
                    : null;
                if (sidebarEl) this._resizeObserver.observe(sidebarEl);
            }

            if (this.win && typeof this.win.MutationObserver === "function" && this.doc && this.doc.body) {
                this._lifecycleObserver = new this.win.MutationObserver(function () {
                    if (self.destroyed) return;
                    if (!self._isRootConnected()) {
                        if (!self.detachTimer) {
                            self.detachTimer = setTimeout(function () {
                                self.detachTimer = null;
                                if (!self._isRootConnected()) {
                                    self.destroy();
                                }
                            }, DETACH_GRACE_MS);
                        }
                    } else if (self.detachTimer) {
                        clearTimeout(self.detachTimer);
                        self.detachTimer = null;
                    }
                });
                this._lifecycleObserver.observe(this.doc.body, { childList: true, subtree: true });
            }
        }

        destroy() {
            if (this.destroyed) return;
            this.destroyed = true;
            this._abortPendingRequest();
            this.latestReqId += 1;
            this._destroySandboxIframe();
            if (this.isExpanded) {
                this.setExpanded(false, false);
            }
            if (this.copyTimer) {
                clearTimeout(this.copyTimer);
                this.copyTimer = null;
            }
            if (this.detachTimer) {
                clearTimeout(this.detachTimer);
                this.detachTimer = null;
            }
            if (this.layoutRaf !== null && this.win && typeof this.win.cancelAnimationFrame === "function") {
                this.win.cancelAnimationFrame(this.layoutRaf);
                this.layoutRaf = null;
            }
            if (this.doc && typeof this.doc.removeEventListener === "function") {
                this.doc.removeEventListener("keydown", this._onDocEsc);
            }
            if (this.win && typeof this.win.removeEventListener === "function") {
                this.win.removeEventListener("resize", this._onWindowLayout);
                this.win.removeEventListener("scroll", this._onWindowLayout);
            }
            if (this._resizeObserver) {
                this._resizeObserver.disconnect();
                this._resizeObserver = null;
            }
            if (this._lifecycleObserver) {
                this._lifecycleObserver.disconnect();
                this._lifecycleObserver = null;
            }
            widgetByRoot.delete(this.root);
        }

        // Wagtail Telepath BoundWidget 标准接口
        getValue() {
            return this.input.value;
        }

        getState() {
            return this.input.value;
        }

        setState(val) {
            this.input.value = val == null ? "" : String(val);
            // setState 仅同步值并复位到未运行空态，绝不自动运行预览
            this._resetToInitialIdleState();
        }

        setInvalid(isInvalid) {
            if (isInvalid) {
                this.input.setAttribute("aria-invalid", "true");
            } else {
                this.input.removeAttribute("aria-invalid");
            }
        }

        getValueForLabel() {
            return this.getValue();
        }

        getTextLabel(opts) {
            var text = String(this.getValueForLabel() || "").trim();
            if (!text) return null;
            var maxLen = opts && opts.maxLength;
            return maxLen && text.length > maxLen ? text.substring(0, maxLen - 1) + "…" : text;
        }

        focus() {
            if (typeof this.input.focus === "function") {
                this.input.focus();
            }
        }

        setCapabilityOptions(capability, options) {
            var existing = this.parentCapabilities.get(capability);
            if (existing) {
                Object.assign(existing, options);
            }
        }
    }

    class InteractiveHTMLSplitWidgetAdapter {
        constructor(htmlTemplate) {
            this.html = htmlTemplate;
        }

        render(placeholder, name, id, initialState, parentCapabilities, options) {
            var renderedHtml = this.html.replace(/__NAME__/g, name).replace(/__ID__/g, id);
            var container = defaultDoc.createElement("div");
            container.innerHTML = renderedHtml.trim();
            var root = container.firstElementChild;
            placeholder.replaceWith(root);
            if (options && options.attributes) {
                Object.keys(options.attributes).forEach(function (k) {
                    root.setAttribute(k, options.attributes[k]);
                });
            }
            var widget = new BoundInteractiveHTMLSplitWidget(root, name, parentCapabilities);
            widget.setState(initialState);
            return widget;
        }

        getByName(name, container) {
            var root = (container && container.querySelector("[data-cb-admin-ih-field]")) || container;
            var existing = widgetByRoot.get(root);
            if (existing && !existing.destroyed) {
                return existing;
            }
            return new BoundInteractiveHTMLSplitWidget(root, name);
        }
    }

    function initInteractiveHTMLSplitWidgets(container, options) {
        var scope = container || defaultDoc;
        if (!scope) return [];
        var roots = [];
        if (scope.matches && scope.matches("[data-cb-admin-ih-field]")) {
            roots.push(scope);
        }
        if (typeof scope.querySelectorAll === "function") {
            Array.prototype.slice
                .call(scope.querySelectorAll("[data-cb-admin-ih-field]"))
                .forEach(function (node) {
                    if (roots.indexOf(node) === -1) {
                        roots.push(node);
                    }
                });
        }
        var mounted = [];
        roots.forEach(function (root) {
            var existing = widgetByRoot.get(root);
            if (existing && !existing.destroyed) {
                mounted.push(existing);
                return;
            }
            var textarea = findTextareaForRoot(root, "");
            if (!textarea) return;
            var instance = new BoundInteractiveHTMLSplitWidget(root, textarea.name || "", null, options);
            mounted.push(instance);
        });
        return mounted;
    }

    function setupBrowserAutoInit() {
        if (!defaultWin || !defaultDoc) return;
        if (defaultWin.telepath && typeof defaultWin.telepath.register === "function") {
            defaultWin.telepath.register(
                "content_blocks.widgets.InteractiveHTMLSplitWidget",
                InteractiveHTMLSplitWidgetAdapter
            );
        }

        var boot = function () {
            initInteractiveHTMLSplitWidgets(defaultDoc);
            if (typeof defaultWin.MutationObserver === "function" && defaultDoc.body) {
                var domObserver = new defaultWin.MutationObserver(function (mutations) {
                    for (var i = 0; i < mutations.length; i += 1) {
                        var added = mutations[i].addedNodes;
                        if (!added || !added.length) continue;
                        for (var j = 0; j < added.length; j += 1) {
                            var node = added[j];
                            if (node && node.nodeType === 1) {
                                initInteractiveHTMLSplitWidgets(node);
                            }
                        }
                    }
                });
                domObserver.observe(defaultDoc.body, { childList: true, subtree: true });
            }
        };

        if (defaultDoc.readyState === "loading") {
            defaultDoc.addEventListener("DOMContentLoaded", boot, { once: true });
        } else {
            boot();
        }
    }

    setupBrowserAutoInit();

    return {
        DEFAULT_MAX_BYTES: DEFAULT_MAX_BYTES,
        WARN_RATIO: WARN_RATIO,
        SANDBOX_ATTR: SANDBOX_ATTR,
        IFRAME_TITLE: IFRAME_TITLE,
        STATUS_LABELS: STATUS_LABELS,
        normalizeLineEndings: normalizeLineEndings,
        encodeUtf8ByteLength: encodeUtf8ByteLength,
        computeUtf8Stats: computeUtf8Stats,
        validateLocalBeforeRequest: validateLocalBeforeRequest,
        resolveStatusState: resolveStatusState,
        classifyPreviewResponse: classifyPreviewResponse,
        getCsrfToken: getCsrfToken,
        createSandboxIframe: createSandboxIframe,
        getExpandedWorkspaceBounds: getExpandedWorkspaceBounds,
        BoundInteractiveHTMLSplitWidget: BoundInteractiveHTMLSplitWidget,
        InteractiveHTMLSplitWidgetAdapter: InteractiveHTMLSplitWidgetAdapter,
        initInteractiveHTMLSplitWidgets: initInteractiveHTMLSplitWidgets
    };
});
