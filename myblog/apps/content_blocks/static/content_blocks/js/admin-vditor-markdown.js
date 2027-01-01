/**
 * Wagtail 8.1 后台 Vditor Markdown 分屏编辑器 + 剪贴板图片上传适配器 (admin-vditor-markdown.js)
 */

(function (rootScope) {
    "use strict";

    var window = rootScope || {};
    var document = window.document;

    var UPLOAD_TOKEN_RE = /<!--cb-vditor-upload:[A-Za-z0-9]+-->/g;
    var pendingUploadsByForm = new WeakMap();

    // B3: 编辑模式偏好与 IR 安全门禁常量（仅允许 sv / ir，禁止 wysiwyg）
    var MODE_STORAGE_KEY = "cb_vditor_edit_mode";
    var DEFAULT_EDIT_MODE = "sv";
    var ALLOWED_EDIT_MODES = ["sv", "ir"];

    // B3: 最小安全语义色白名单（与 content_blocks/semantic_marks.py 与 sanitizer.py 保持一致）
    var SEMANTIC_COLOR_ITEMS = [
        { key: "red", className: "cb-semantic-red", label: "红 · 重点/危险", fallbackText: "重点内容" },
        { key: "orange", className: "cb-semantic-orange", label: "橙 · 提醒", fallbackText: "提醒内容" },
        { key: "yellow", className: "cb-semantic-yellow", label: "黄 · 荧光底重点", fallbackText: "高亮内容" },
        { key: "green", className: "cb-semantic-green", label: "绿 · 主题强调", fallbackText: "强调内容" },
        { key: "blue", className: "cb-semantic-blue", label: "蓝 · 参考", fallbackText: "参考内容" }
    ];
    var SEMANTIC_COLOR_MAP = {};
    var SEMANTIC_COLOR_CLASSES = [];
    for (var sci = 0; sci < SEMANTIC_COLOR_ITEMS.length; sci += 1) {
        SEMANTIC_COLOR_MAP[SEMANTIC_COLOR_ITEMS[sci].key] = SEMANTIC_COLOR_ITEMS[sci].className;
        SEMANTIC_COLOR_CLASSES.push(SEMANTIC_COLOR_ITEMS[sci].className);
    }

    // 类名严格大小写敏感（仅允许全小写 cb-semantic-*，与后端 sanitizer.py 保持一致）
    var SEMANTIC_SPAN_OPEN_EXACT_RE = /^<[sS][pP][aA][nN]\s+[cC][lL][aA][sS][sS]=(?:"(cb-semantic-(?:red|orange|yellow|green|blue))"|'(cb-semantic-(?:red|orange|yellow|green|blue))')\s*>$/;
    var COMPLEX_IR_REASON_LABELS = {
        directive: "自定义容器块 (:::)",
        table_span: "复杂合并表格 (rowspan/colspan)",
        mermaid: "Mermaid 图表",
        math: "数学公式 (Math)",
        asset_uri: "受控媒体协议 (asset://)",
        raw_html: "未受控原始 HTML"
    };

    function getActiveWindow() {
        return typeof globalThis !== "undefined" && globalThis.window ? globalThis.window : window;
    }

    function getActiveDocument() {
        var win = getActiveWindow();
        if (win && win.document) return win.document;
        if (typeof globalThis !== "undefined" && globalThis.document) return globalThis.document;
        return document;
    }

    function normalizeEditMode(value) {
        if (typeof value !== "string") return null;
        var trimmed = value.trim().toLowerCase();
        return ALLOWED_EDIT_MODES.indexOf(trimmed) !== -1 ? trimmed : null;
    }

    function readPreferredVditorMode(storage) {
        try {
            var store = storage || (getActiveWindow() && getActiveWindow().localStorage);
            if (!store || typeof store.getItem !== "function") return null;
            return normalizeEditMode(store.getItem(MODE_STORAGE_KEY));
        } catch (_e) {
            return null;
        }
    }

    function writePreferredVditorMode(mode, storage) {
        var normalized = normalizeEditMode(mode);
        if (!normalized) return false;
        try {
            var store = storage || (getActiveWindow() && getActiveWindow().localStorage);
            if (!store || typeof store.setItem !== "function") return false;
            store.setItem(MODE_STORAGE_KEY, normalized);
            return true;
        } catch (_e) {
            return false;
        }
    }

    /**
     * 按 CommonMark 精确反引号长度配对规则逐行剥离行内代码片段，
     * 避免代码示例中的 `$x$`、`<div>`、`asset://` 误触发 IR 门禁，
     * 同时保证未配对反引号保持原样、不会吞噬后续 HTML 或公式。
     */
    function stripInlineCodeSpans(text) {
        var lines = String(text || "").split("\n");
        var outLines = [];
        for (var li = 0; li < lines.length; li += 1) {
            var line = lines[li];
            var len = line.length;
            var out = "";
            var i = 0;
            while (i < len) {
                if (line.charAt(i) !== "`") {
                    out += line.charAt(i);
                    i += 1;
                    continue;
                }
                var openEnd = i;
                while (openEnd < len && line.charAt(openEnd) === "`") {
                    openEnd += 1;
                }
                var runLen = openEnd - i;
                var closeStart = -1;
                var j = openEnd;
                while (j < len) {
                    if (line.charAt(j) !== "`") {
                        j += 1;
                        continue;
                    }
                    var tickEnd = j;
                    while (tickEnd < len && line.charAt(tickEnd) === "`") {
                        tickEnd += 1;
                    }
                    if (tickEnd - j === runLen) {
                        closeStart = j;
                        break;
                    }
                    j = tickEnd;
                }
                if (closeStart !== -1) {
                    out += " ";
                    i = closeStart + runLen;
                } else {
                    out += line.slice(i, openEnd);
                    i = openEnd;
                }
            }
            outLines.push(out);
        }
        return outLines.join("\n");
    }

    function isSafeAutolinkTag(tagStr) {
        return /^<(?:https?:\/\/[^\s<>]+|mailto:[^\s<>]+|[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+)>$/i.test(tagStr);
    }

    /**
     * 判断字符串指定下标前的连续反斜杠是否为奇数（仅奇数个反斜杠才真正转义目标字符）。
     */
    function isBackslashEscaped(str, index) {
        var backslashes = 0;
        var pos = index - 1;
        while (pos >= 0 && str.charAt(pos) === "\\") {
            backslashes += 1;
            pos -= 1;
        }
        return (backslashes % 2) === 1;
    }

    /**
     * 检测未转义的 $...$ 与 $$...$$ 数学公式；支持末尾偶数反斜杠（如 $a\\$），
     * 避免将价格 $99 / 转义 \$100 误判为公式。
     */
    function hasDollarMath(mathText) {
        if (/(?:^|\n)[ \t]{0,3}\$\$[ \t]*(?:\n|$)/.test(mathText)) {
            return true;
        }
        var len = mathText.length;
        var blockOpen = -1;
        for (var i = 0; i < len - 1; i += 1) {
            if (mathText.charAt(i) === "$" && mathText.charAt(i + 1) === "$" && !isBackslashEscaped(mathText, i)) {
                if (blockOpen === -1) {
                    blockOpen = i + 2;
                    i += 1;
                } else {
                    if (i > blockOpen) {
                        return true;
                    }
                    blockOpen = i + 2;
                    i += 1;
                }
            }
        }
        var lines = mathText.split("\n");
        for (var li = 0; li < lines.length; li += 1) {
            var line = lines[li];
            var lLen = line.length;
            var openIdx = -1;
            for (var j = 0; j < lLen; j += 1) {
                if (line.charAt(j) !== "$") continue;
                if (isBackslashEscaped(line, j)) continue;
                if (
                    (j > 0 && line.charAt(j - 1) === "$" && !isBackslashEscaped(line, j - 1)) ||
                    (j + 1 < lLen && line.charAt(j + 1) === "$")
                ) {
                    continue;
                }
                if (openIdx === -1) {
                    if (j + 1 < lLen && !/\s/.test(line.charAt(j + 1))) {
                        openIdx = j;
                    }
                } else {
                    if (j > openIdx + 1 && !/\s/.test(line.charAt(j - 1))) {
                        return true;
                    }
                    openIdx = (j + 1 < lLen && !/\s/.test(line.charAt(j + 1))) ? j : -1;
                }
            }
        }
        return false;
    }

    /**
     * 检测 Markdown 是否包含不适合在 Vditor IR 模式下往返编辑的复杂语法：
     * ::: 容器块、rowspan/colspan、mermaid、math、asset://、未知 raw HTML。
     * 白名单语义色 <span class="cb-semantic-*">...</span> 与 <br> 视为安全内联标记并放行。
     */
    function detectComplexMarkdownForIr(markdown) {
        var raw = String(markdown || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        var reasons = [];
        var reasonSet = {};

        function addReason(code) {
            if (!reasonSet[code]) {
                reasonSet[code] = true;
                reasons.push(code);
            }
        }

        if (!raw.trim()) {
            return { safe: true, reasons: [], labels: [], message: "" };
        }

        var lines = raw.split("\n");
        var plainLines = [];
        var inFence = false;
        var fenceChar = "";
        var fenceLen = 0;
        var fenceLang = "";
        var fenceQuoteDepth = 0;
        var fenceBuffer = [];

        function checkFenceLang(lang) {
            if (lang === "mermaid") {
                addReason("mermaid");
            } else if (lang === "math" || lang === "latex" || lang === "katex") {
                addReason("math");
            }
        }

        for (var i = 0; i < lines.length; i += 1) {
            var line = lines[i];
            var bqMatch = line.match(/^((?:[ \t]{0,3}> ?)*)(.*)$/);
            var bqPrefix = bqMatch ? bqMatch[1] : "";
            var strippedLine = bqMatch ? bqMatch[2] : line;
            var bqDepth = bqPrefix ? (bqPrefix.match(/>/g) || []).length : 0;

            if (inFence && bqDepth < fenceQuoteDepth) {
                // 退出引用块时关闭引用内尚未显式闭合的代码围栏，防止吞噬后续普通正文
                checkFenceLang(fenceLang);
                inFence = false;
                fenceChar = "";
                fenceLen = 0;
                fenceLang = "";
                fenceQuoteDepth = 0;
                fenceBuffer = [];
            }

            if (!inFence) {
                var openMatch = strippedLine.match(/^[ \t]{0,3}(`{3,}|~{3,})(.*)$/);
                if (openMatch) {
                    var candChar = openMatch[1].charAt(0);
                    var infoStr = openMatch[2] || "";
                    // CommonMark：反引号代码围栏的 info string 中不得出现任何反引号
                    if (candChar !== "`" || infoStr.indexOf("`") === -1) {
                        inFence = true;
                        fenceChar = candChar;
                        fenceLen = openMatch[1].length;
                        var langMatch = infoStr.trim().match(/^([^\s]+)/);
                        fenceLang = langMatch ? langMatch[1].toLowerCase() : "";
                        fenceQuoteDepth = bqDepth;
                        fenceBuffer = [];
                        continue;
                    }
                }
                plainLines.push(line);
            } else {
                var closeRe = new RegExp("^[ \\t]{0,3}" + (fenceChar === "`" ? "`" : "~") + "{" + fenceLen + ",}[ \\t]*$");
                if (closeRe.test(strippedLine)) {
                    checkFenceLang(fenceLang);
                    inFence = false;
                    fenceChar = "";
                    fenceLen = 0;
                    fenceLang = "";
                    fenceQuoteDepth = 0;
                    fenceBuffer = [];
                } else {
                    fenceBuffer.push(line);
                }
            }
        }

        // 未闭合代码围栏不得吞噬后续正文，将其内容回放至普通行继续扫描
        if (inFence) {
            checkFenceLang(fenceLang);
            for (var fb = 0; fb < fenceBuffer.length; fb += 1) {
                plainLines.push(fenceBuffer[fb]);
            }
        }

        var nonFenceText = plainLines.join("\n");

        // 1. 自定义容器块（:::）
        if (/^[ \t]{0,3}:::/m.test(nonFenceText)) {
            addReason("directive");
        }

        var withoutInlineCode = stripInlineCodeSpans(nonFenceText);

        // 2. 受控媒体协议（asset://）
        if (/asset:\/\//i.test(withoutInlineCode)) {
            addReason("asset_uri");
        }

        // 3. 数学公式（剥离 http(s)/mailto URL 后再检测，避免 URL 中的 $ 误报）
        var mathText = withoutInlineCode.replace(/(?:https?:\/\/|mailto:)[^\s<>()]+/gi, " ");
        var hasDollarFormula = hasDollarMath(mathText);
        var hasLatexInlineMath = /(?:^|[^\\])(?:\\\\)*\\\((?:\\\\|\\(?!\))|[^\\\n])+?\\\)/.test(mathText);
        var hasLatexBlockMath = /(?:^|[^\\])(?:\\\\)*\\\[(?:\\\\|\\(?!\])|[^\\])+?\\\]/.test(mathText);
        if (hasDollarFormula || hasLatexInlineMath || hasLatexBlockMath) {
            addReason("math");
        }

        // 4. 合并单元格表格属性（rowspan / colspan）
        if (/<[a-zA-Z][^>]*\b(?:rowspan|colspan)\s*=/i.test(withoutInlineCode)) {
            addReason("table_span");
        }

        // 5. 未知 raw HTML（放行标准 autolink、<br> 与严格配对的五色语义 <span class="cb-semantic-*">）
        var tagRe = /<!--[\s\S]*?-->|<\/?[a-zA-Z][a-zA-Z0-9-]*\b[^>]*>/g;
        var openSemanticSpans = 0;
        var match;
        while ((match = tagRe.exec(withoutInlineCode)) !== null) {
            var token = match[0];
            if (token.indexOf("<!--") === 0) {
                // 忽略临时上传占位注释；其他 HTML 注释视为 raw HTML
                if (!/^<!--cb-vditor-upload:[A-Za-z0-9]+-->$/.test(token)) {
                    addReason("raw_html");
                }
                continue;
            }
            if (isSafeAutolinkTag(token)) continue;
            if (/^<br\s*\/?>$/i.test(token)) continue;
            if (SEMANTIC_SPAN_OPEN_EXACT_RE.test(token)) {
                openSemanticSpans += 1;
                continue;
            }
            if (/^<\/span\s*>$/i.test(token)) {
                if (openSemanticSpans > 0) {
                    openSemanticSpans -= 1;
                    continue;
                }
                addReason("raw_html");
                continue;
            }
            addReason("raw_html");
        }
        if (openSemanticSpans > 0) {
            addReason("raw_html");
        }

        var labels = reasons.map(function (code) {
            return COMPLEX_IR_REASON_LABELS[code] || code;
        });
        var message = reasons.length > 0
            ? ("当前正文包含不适合即时渲染（IR）的复杂语法（" + labels.join("、") + "），已保持分屏预览（SV）模式以避免源码改写。")
            : "";

        return {
            safe: reasons.length === 0,
            reasons: reasons,
            labels: labels,
            message: message
        };
    }

    function canSwitchToIrMode(markdown) {
        return detectComplexMarkdownForIr(markdown);
    }

    /**
     * 解析初始编辑模式：默认 sv；优先读取合法的 sv/ir 偏好；
     * 若候选模式为 ir 但初始正文包含复杂语法，则安全回落到 sv。
     */
    function resolveInitialVditorMode(markdown, options) {
        var opts = options || {};
        var preferred = opts.preferredMode !== undefined
            ? normalizeEditMode(opts.preferredMode)
            : readPreferredVditorMode(opts.storage);
        var datasetMode = normalizeEditMode(opts.datasetMode);
        var candidate = preferred || datasetMode || DEFAULT_EDIT_MODE;

        if (candidate === "ir") {
            var check = detectComplexMarkdownForIr(markdown);
            if (!check.safe) {
                return {
                    mode: DEFAULT_EDIT_MODE,
                    preferredMode: preferred,
                    forcedFallback: true,
                    check: check,
                    message: check.message
                };
            }
        }
        return {
            mode: candidate,
            preferredMode: preferred,
            forcedFallback: false,
            check: { safe: true, reasons: [], labels: [], message: "" },
            message: ""
        };
    }

    function normalizeSemanticColorClass(colorOrClass) {
        if (typeof colorOrClass !== "string") return null;
        var raw = colorOrClass.trim().toLowerCase();
        if (!raw) return null;
        if (Object.prototype.hasOwnProperty.call(SEMANTIC_COLOR_MAP, raw)) {
            return SEMANTIC_COLOR_MAP[raw];
        }
        return SEMANTIC_COLOR_CLASSES.indexOf(raw) !== -1 ? raw : null;
    }

    function stripSemanticColorWrapper(text) {
        var raw = String(text == null ? "" : text);
        if (raw.indexOf("<") === -1) return raw;

        var spanTagRe = /<\/[sS][pP][aA][nN]\s*>|<[sS][pP][aA][nN](?=[\s>])[^>]*>/g;
        var tokens = [];
        var stack = [];
        var lastIndex = 0;
        var match;

        while ((match = spanTagRe.exec(raw)) !== null) {
            if (match.index > lastIndex) {
                tokens.push({ text: raw.slice(lastIndex, match.index), drop: false });
            }
            var tag = match[0];
            if (tag.charAt(1) === "/") {
                if (stack.length > 0) {
                    var top = stack.pop();
                    if (top.semantic) {
                        tokens[top.tokenIndex].drop = true;
                        tokens.push({ text: tag, drop: true });
                    } else {
                        tokens.push({ text: tag, drop: false });
                    }
                } else {
                    tokens.push({ text: tag, drop: false });
                }
            } else {
                var isSemantic = SEMANTIC_SPAN_OPEN_EXACT_RE.test(tag);
                var tokIdx = tokens.length;
                // 语义色起始标签即使缺少配对闭合标签也一并剥离，防止残留孤立 <span>；
                // 非语义色标签（如 <span class="hljs-keyword">）始终原样保留。
                tokens.push({ text: tag, drop: isSemantic });
                stack.push({ semantic: isSemantic, tokenIndex: tokIdx });
            }
            lastIndex = spanTagRe.lastIndex;
        }
        if (lastIndex < raw.length) {
            tokens.push({ text: raw.slice(lastIndex), drop: false });
        }

        var out = "";
        for (var i = 0; i < tokens.length; i += 1) {
            if (!tokens[i].drop) {
                out += tokens[i].text;
            }
        }
        return out;
    }

    function escapeAngleBrackets(text) {
        return String(text || "").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }

    /**
     * 判断选中文本是否属于行内代码、代码块围栏或裸 URL；
     * 对这类文本套用 <span> 会破坏 Markdown 语法或链接解析，需拒绝包裹。
     */
    function isUnsafeSemanticColorText(text) {
        var trimmed = String(text || "").trim();
        if (!trimmed) return false;
        if (/`{3,}|~{3,}/.test(trimmed)) return true;
        var openTicks = trimmed.match(/^`+/);
        if (openTicks) {
            var tickRun = openTicks[0];
            if (trimmed.length > tickRun.length * 2 && trimmed.slice(-tickRun.length) === tickRun) {
                return true;
            }
        }
        if (/^(?:https?:\/\/|mailto:|asset:\/\/)\S+$/i.test(trimmed)) {
            return true;
        }
        if (isSafeAutolinkTag(trimmed)) {
            return true;
        }
        return false;
    }

    /**
     * 构造最小安全语义色 HTML：仅输出白名单 class（cb-semantic-red/orange/yellow/green/blue），
     * 零内联 style，不嵌套重复 span，并转义非白名单尖括号。
     * 若选中文本为行内代码、代码围栏或裸 URL，返回 null 交由调用方提示而不破坏原文。
     */
    function wrapSemanticColor(text, colorOrClass, fallbackText) {
        var cls = normalizeSemanticColorClass(colorOrClass);
        if (!cls) return null;
        var item = null;
        for (var i = 0; i < SEMANTIC_COLOR_ITEMS.length; i += 1) {
            if (SEMANTIC_COLOR_ITEMS[i].className === cls) {
                item = SEMANTIC_COLOR_ITEMS[i];
                break;
            }
        }
        var rawText = text == null ? "" : String(text);
        var unwrapped = stripSemanticColorWrapper(rawText);
        if (isUnsafeSemanticColorText(unwrapped)) {
            return null;
        }
        var content = unwrapped.trim()
            ? escapeAngleBrackets(unwrapped)
            : escapeAngleBrackets(fallbackText || (item ? item.fallbackText : "重点文本"));
        return '<span class="' + cls + '">' + content + "</span>";
    }

    function getCsrfToken(root) {
        var doc = getActiveDocument();
        var form = root ? root.closest("form") : null;
        var inp = (form && form.querySelector('input[name="csrfmiddlewaretoken"]')) ||
            (doc && doc.querySelector('input[name="csrfmiddlewaretoken"]'));
        if (inp && inp.value) return inp.value;
        var match = doc && doc.cookie ? doc.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/) : null;
        return match ? decodeURIComponent(match[1]) : "";
    }

    function stripTransientUploadTokens(value) {
        return String(value || "").replace(UPLOAD_TOKEN_RE, "");
    }


    function dispatchTextareaEvents(textarea) {
        if (!textarea || typeof textarea.dispatchEvent !== "function") return;
        var win = getActiveWindow();
        var EventCtor = (win && win.Event) || (typeof Event !== "undefined" ? Event : null);
        if (EventCtor) {
            textarea.dispatchEvent(new EventCtor("input", { bubbles: true }));
            textarea.dispatchEvent(new EventCtor("change", { bubbles: true }));
        } else {
            textarea.dispatchEvent({ type: "input", bubbles: true });
            textarea.dispatchEvent({ type: "change", bubbles: true });
        }
    }

    function bindFormSubmitGuard(form) {
        if (window.CBEditorUploadCoordinator && typeof window.CBEditorUploadCoordinator.update === "function") {
            return;
        }
        if (!form || form.hasAttribute("data-cb-vditor-guard-bound")) return;
        form.setAttribute("data-cb-vditor-guard-bound", "true");
        form.addEventListener("submit", function (e) {
            var count = pendingUploadsByForm.get(form) || 0;
            if (count > 0) {
                e.preventDefault();
                window.alert("仍有图片正在上传中，请等待上传完成后再保存或发布。");
            }
        });
    }

    function adjustPending(form, delta) {
        if (!form) return;
        if (window.CBEditorUploadCoordinator && typeof window.CBEditorUploadCoordinator.update === "function") {
            window.CBEditorUploadCoordinator.update(form, delta);
            return;
        }
        var cur = pendingUploadsByForm.get(form) || 0;
        pendingUploadsByForm.set(form, Math.max(0, cur + delta));
    }

    function rewritePreviewAssets(htmlStr) {
        if (!htmlStr || htmlStr.indexOf("asset://") === -1) return htmlStr;
        return htmlStr
            .replace(/asset:\/\/image\/([0-9a-fA-F-]{36})/g, "/media-gateway/image/$1/")
            .replace(/asset:\/\/document\/([0-9a-fA-F-]{36})/g, "/media-gateway/document/$1/");
    }

    function mapPctToBucketClass(pct) {
        if (pct <= 29) return "cb-img-w-25";
        if (pct <= 41) return "cb-img-w-33";
        if (pct <= 58) return "cb-img-w-50";
        if (pct <= 70) return "cb-img-w-67";
        if (pct <= 87) return "cb-img-w-75";
        return "cb-img-w-100";
    }

    function parseImageAltAndAttrs(rawAlt) {
        var altText = String(rawAlt || "");
        var pipeIdx = altText.lastIndexOf("|");
        if (pipeIdx === -1) return { alt: altText, attrs: null };

        var baseAlt = altText.slice(0, pipeIdx);
        var spec = altText.slice(pipeIdx + 1).trim();
        if (!spec) return { alt: altText, attrs: null };

        var tokens = spec.split(/[,;\s]+/).filter(Boolean);
        if (tokens.length === 0) return { alt: altText, attrs: null };

        var presetPx = { sm: "240", md: "480", lg: "720" };
        var attrs = {};
        var classes = ["cb-img-sized"];

        for (var i = 0; i < tokens.length; i++) {
            var low = tokens[i].toLowerCase();
            if (presetPx[low]) {
                attrs.width = presetPx[low];
                continue;
            }
            if (low === "full") {
                classes.push("cb-img-w-100", "cb-image--full");
                continue;
            }
            if (low === "left" || low === "center" || low === "right") {
                classes.push("cb-img-align-" + low, "cb-image--" + low);
                continue;
            }
            if (low === "card" || low === "framed" || low === "accent") {
                classes.push("cb-image--card");
                continue;
            }
            var mDim = low.match(/^(\d{2,4})x(\d{2,4})(?:px)?$/);
            if (mDim) {
                var w1 = parseInt(mDim[1], 10);
                var h1 = parseInt(mDim[2], 10);
                if (w1 < 16 || w1 > 4000 || h1 < 16 || h1 > 4000) return { alt: altText, attrs: null };
                attrs.width = String(w1);
                attrs.height = String(h1);
                continue;
            }
            var mPx = low.match(/^(?:(?:w|width)=)?(\d{2,4})(?:px)?$/);
            if (mPx) {
                var w2 = parseInt(mPx[1], 10);
                if (w2 < 16 || w2 > 4000) return { alt: altText, attrs: null };
                attrs.width = String(w2);
                continue;
            }
            var mH = low.match(/^(?:h|height)=(\d{2,4})(?:px)?$/);
            if (mH) {
                var h2 = parseInt(mH[1], 10);
                if (h2 < 16 || h2 > 4000) return { alt: altText, attrs: null };
                attrs.height = String(h2);
                continue;
            }
            var mPct = low.match(/^(?:(?:w|width)=)?(\d{1,3})%$/);
            if (mPct) {
                var pct = parseInt(mPct[1], 10);
                if (pct < 5 || pct > 100) return { alt: altText, attrs: null };
                classes.push(mapPctToBucketClass(pct));
                continue;
            }
            var mAlign = low.match(/^align=(left|center|right)$/);
            if (mAlign) {
                classes.push("cb-img-align-" + mAlign[1], "cb-image--" + mAlign[1]);
                continue;
            }
            return { alt: altText, attrs: null };
        }
        attrs.className = Array.from(new Set(classes)).join(" ");
        return { alt: baseAlt.trim(), attrs: attrs };
    }

    function applyImageSizingToElement(img) {
        if (!img || img.tagName !== "IMG") return;
        var rawAlt = img.getAttribute("alt") || "";
        var parsed = parseImageAltAndAttrs(rawAlt);
        if (parsed.attrs) {
            img.setAttribute("alt", parsed.alt);
            if (parsed.attrs.width && !img.getAttribute("width")) {
                img.setAttribute("width", parsed.attrs.width);
            }
            if (parsed.attrs.height && !img.getAttribute("height")) {
                img.setAttribute("height", parsed.attrs.height);
            }
            parsed.attrs.className.split(/\s+/).forEach(function (cls) {
                if (cls) img.classList.add(cls);
            });
        }
        img.setAttribute("data-cb-raw-alt", rawAlt);
    }

    function transformTableRichContent(table, doc) {
        var cells = table.querySelectorAll("td, th");
        cells.forEach(function (cell) {
            var walker = doc.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
            var textNodes = [];
            var node;
            while ((node = walker.nextNode())) {
                if (!node.nodeValue) continue;
                var p = node.parentElement;
                if (p && p.closest("code, pre, script, style, textarea, .language-math, .katex, .cb-math, mjx-container")) continue;
                if (
                    node.nodeValue.indexOf("`") !== -1 ||
                    node.nodeValue.indexOf("![") !== -1
                ) {
                    textNodes.push(node);
                }
            }
            textNodes.forEach(function (textNode) {
                var text = textNode.nodeValue;
                var tokenRe = /```([a-zA-Z0-9_+#.-]*)[ \t]*\r?\n([\s\S]*?)\r?\n[ \t]*```|`([^`\n]+)`|!\[([^\]]*)\]\(((?:https?:\/\/|\/media-gateway\/image\/)[^\s)]+)\)/g;
                var frag = doc.createDocumentFragment();
                var lastIdx = 0;
                var m;
                var changed = false;
                while ((m = tokenRe.exec(text)) !== null) {
                    changed = true;
                    if (m.index > lastIdx) {
                        frag.appendChild(doc.createTextNode(text.slice(lastIdx, m.index)));
                    }
                    if (m[2] !== undefined) {
                        var lang = (m[1] || "plaintext").trim().toLowerCase();
                        var pre = doc.createElement("pre");
                        var code = doc.createElement("code");
                        code.className = "language-" + lang;
                        code.textContent = m[2];
                        pre.appendChild(code);
                        frag.appendChild(pre);
                    } else if (m[3] !== undefined) {
                        var inlineCode = doc.createElement("code");
                        inlineCode.className = "cb-inline-code";
                        inlineCode.textContent = m[3];
                        frag.appendChild(inlineCode);
                    } else if (m[5] !== undefined) {
                        var img = doc.createElement("img");
                        img.setAttribute("src", m[5]);
                        img.setAttribute("alt", m[4] || "");
                        img.setAttribute("loading", "lazy");
                        frag.appendChild(img);
                    }
                    lastIdx = tokenRe.lastIndex;
                }
                if (!changed) return;
                if (lastIdx < text.length) {
                    frag.appendChild(doc.createTextNode(text.slice(lastIdx)));
                }
                textNode.replaceWith(frag);
            });
        });
    }

    function isDarkAdminTheme() {
        var win = getActiveWindow();
        var doc = getActiveDocument();
        var root = doc && doc.documentElement;
        var body = doc && doc.body;
        if (!root) return false;
        return (
            (root.classList && root.classList.contains("w-theme-dark")) ||
            (root.dataset && root.dataset.theme === "dark") ||
            (body && body.dataset && body.dataset.theme === "dark") ||
            (win && win.matchMedia && win.matchMedia("(prefers-color-scheme: dark)").matches &&
             !(root.classList && root.classList.contains("w-theme-light")))
        );
    }

    function getAdminFullscreenBounds() {
        var doc = getActiveDocument();
        var win = getActiveWindow();
        var main = doc && typeof doc.getElementById === "function" ? doc.getElementById("main") : null;
        var header = main && main.querySelector(".w-slim-header");
        var mainRect = main ? main.getBoundingClientRect() : null;
        var headerRect = header ? header.getBoundingClientRect() : null;
        var top = headerRect ? Math.max(0, Math.round(headerRect.bottom)) : 0;
        var left = mainRect ? Math.max(0, Math.round(mainRect.left)) : 0;
        var innerWidth = (win && typeof win.innerWidth === "number") ? win.innerWidth : 1280;
        var innerHeight = (win && typeof win.innerHeight === "number") ? win.innerHeight : 778;
        var right = mainRect ? Math.min(innerWidth, Math.round(mainRect.right)) : innerWidth;
        var width = Math.max(320, right - left);
        var height = Math.max(240, innerHeight - top);
        return { top: top, left: left, width: width, height: height };
    }

    function syncBodyFullscreenLock() {
        var doc = getActiveDocument();
        if (!doc || !doc.body) return;
        var hasActive = !!(typeof doc.querySelector === "function" && doc.querySelector(".cb-vditor-editor.vditor--fullscreen, .cb-vditor-editor .vditor--fullscreen"));
        doc.body.classList.toggle("cb-vditor-fullscreen-active", hasActive);
    }

    function transformTableMath(table, doc) {
        var activeDoc = doc || getActiveDocument();
        if (!activeDoc || !table || typeof activeDoc.createTreeWalker !== "function") return;
        var showText = typeof NodeFilter !== "undefined" ? NodeFilter.SHOW_TEXT : 4;
        var walker = activeDoc.createTreeWalker(table, showText);
        var textNodes = [];
        var node;
        while ((node = walker.nextNode())) {
            var rawVal = node.nodeValue || "";
            if (rawVal.indexOf("$") === -1 && rawVal.indexOf("\\(") === -1 && rawVal.indexOf("\\[") === -1) continue;
            var p = node.parentElement;
            if (p && p.closest("code, pre, script, style, textarea, .language-math, .katex, .cb-math, mjx-container")) continue;
            textNodes.push(node);
        }
        textNodes.forEach(function (textNode) {
            var text = textNode.nodeValue;
            var combined = /(?<!\\)\$\$([\s\S]+?)(?<!\\)\$\$|(?<!\\)\\\[([\s\S]+?)(?<!\\)\\\]|(?<!\\)\\\(([^\n]+?)(?<!\\)\\\)|(?<![\\$])\$(?!\$)(?!\s)([^$\n]+?)(?<!\s)(?<!\\)\$(?![$0-9])/g;
            var frag = activeDoc.createDocumentFragment();
            var lastIndex = 0;
            var match;
            var changed = false;
            while ((match = combined.exec(text)) !== null) {
                var isBlock = match[1] !== undefined || match[2] !== undefined;
                var tex = (match[1] || match[2] || match[3] || match[4] || "").trim();
                if (!tex) continue;
                changed = true;
                if (match.index > lastIndex) {
                    frag.appendChild(activeDoc.createTextNode(text.slice(lastIndex, match.index)));
                }
                var mathEl = activeDoc.createElement(isBlock ? "div" : "span");
                mathEl.className = "language-math";
                if (isBlock) mathEl.setAttribute("data-type", "math-block");
                mathEl.textContent = tex;
                frag.appendChild(mathEl);
                lastIndex = combined.lastIndex;
            }
            if (!changed) return;
            if (lastIndex < text.length) {
                frag.appendChild(activeDoc.createTextNode(text.slice(lastIndex)));
            }
            textNode.replaceWith(frag);
        });
    }

    // 在 preview.transform 阶段将 .language-math（含 pre > code 与表格）直接转为 .cb-math[data-tex]
    // 并移除 .language-math，避免 Vditor 自带 KaTeX 抢跑，统一交给公共 renderContentMath（KaTeX + MathJax4）。
    function transformPreviewMathNodes(root, doc) {
        var activeDoc = doc || getActiveDocument();
        if (!root || !activeDoc || typeof root.querySelectorAll !== "function") return 0;
        var count = 0;
        Array.from(root.querySelectorAll(".language-math")).forEach(function (node) {
            if (!node.parentNode || (node.closest && node.closest(".cb-math"))) return;
            var isPreCode = node.tagName === "CODE" && node.parentElement && node.parentElement.tagName === "PRE";
            var target = (isPreCode && node.parentElement.textContent.trim() === node.textContent.trim()
                && (!node.parentElement.children || node.parentElement.children.length === 1))
                ? node.parentElement
                : node;
            if (!target.parentNode) return;
            var tex = (node.textContent || "").replace(/\u00a0/g, " ").trim();
            if (!tex) {
                if (node.classList) node.classList.remove("language-math");
                return;
            }
            var isBlock = node.tagName === "DIV" || isPreCode || node.getAttribute("data-type") === "math-block";
            var host = activeDoc.createElement(isBlock ? "div" : "span");
            host.className = isBlock ? "cb-math cb-math-block" : "cb-math cb-math-inline";
            host.setAttribute("data-cb-math", isBlock ? "display" : "inline");
            host.setAttribute("data-tex", tex);
            host.textContent = isBlock ? ("$$" + tex + "$$") : ("$" + tex + "$");
            target.replaceWith(host);
            count += 1;
        });
        return count;
    }

    function transformVditorPreviewHtml(htmlStr, svgCache) {
        var rewritten = rewritePreviewAssets(htmlStr || "");
        var tpl = document.createElement("template");
        tpl.innerHTML = rewritten;
        var theme = isDarkAdminTheme() ? "dark" : "default";

        // 0. 实时预览受控对齐指令块（::: align-left|center|right ... :::）
        var pList = Array.from(tpl.content.querySelectorAll("p"));
        var openMarkerRe = /^:::\s*(align-(?:left|center|right))\s*$/;
        for (var pi = 0; pi < pList.length; pi++) {
            var pStart = pList[pi];
            if (!pStart.parentNode) continue;
            // 先用逐行状态机处理单个 <p> 内含一个或多个 ::: align-* 块以及与普通行紧邻的场景
            var rawLines = (pStart.innerHTML || "").split(/<br\s*\/?>\s*\n?|\n/i);
            var hasAlignLine = rawLines.some(function (lineHtml) {
                return openMarkerRe.test(lineHtml.replace(/<[^>]+>/g, "").trim());
            });
            if (hasAlignLine && rawLines.length >= 2) {
                var segFrag = document.createDocumentFragment();
                var openKind = null;
                var openBuf = [];
                var plainBuf = [];
                var flushPlain = function () {
                    if (!plainBuf.length) return;
                    var pp = document.createElement("p");
                    pp.innerHTML = plainBuf.join("<br>");
                    segFrag.appendChild(pp);
                    plainBuf = [];
                };
                for (var li = 0; li < rawLines.length; li++) {
                    var lineHtml = rawLines[li];
                    var linePlain = lineHtml.replace(/<[^>]+>/g, "").trim();
                    if (!openKind) {
                        var mLineOpen = linePlain.match(openMarkerRe);
                        if (mLineOpen) {
                            flushPlain();
                            openKind = mLineOpen[1];
                            openBuf = [];
                            continue;
                        }
                        plainBuf.push(lineHtml);
                    } else {
                        if (linePlain === ":::") {
                            var boxEl = document.createElement("div");
                            boxEl.className = "cb-align-block cb-" + openKind;
                            var boxP = document.createElement("p");
                            boxP.innerHTML = openBuf.join("<br>");
                            boxEl.appendChild(boxP);
                            segFrag.appendChild(boxEl);
                            openKind = null;
                            openBuf = [];
                        } else {
                            openBuf.push(lineHtml);
                        }
                    }
                }
                if (openKind) {
                    // 未闭合时可能是跨 <p> 对齐块的首行，若整段仅此未闭合开标记则交由下方跨段落状态机处理
                    if (plainBuf.length === 0 && segFrag.childNodes.length === 0) {
                        openKind = null;
                    } else {
                        plainBuf.push("::: " + openKind);
                        plainBuf = plainBuf.concat(openBuf);
                        flushPlain();
                        pStart.replaceWith(segFrag);
                        continue;
                    }
                } else {
                    flushPlain();
                    if (segFrag.childNodes.length > 0) {
                        pStart.replaceWith(segFrag);
                        continue;
                    }
                }
            }
            var mStart = (pStart.textContent || "").trim().match(openMarkerRe);
            if (!mStart) continue;
            var between = [];
            var cur = pStart.nextSibling;
            var closeNode = null;
            while (cur) {
                if (cur.nodeType === 1 && cur.tagName === "P" && (cur.textContent || "").trim() === ":::") {
                    closeNode = cur;
                    break;
                }
                between.push(cur);
                cur = cur.nextSibling;
            }
            if (closeNode) {
                var box = document.createElement("div");
                box.className = "cb-align-block cb-" + mStart[1];
                pStart.parentNode.insertBefore(box, pStart);
                between.forEach(function (node) { box.appendChild(node); });
                pStart.remove();
                closeNode.remove();
            }
        }

        // 1. 增强原生 HTML 表格单元格代码/图片预览，转换表格内公式为 KaTeX，并包裹宽表格滚动容器
        tpl.content.querySelectorAll("table").forEach(function (table) {
            transformTableRichContent(table, document);
            transformTableMath(table, document);
            if (table.parentElement && table.parentElement.classList.contains("cb-vditor-table-scroll")) return;
            var wrap = document.createElement("div");
            wrap.className = "cb-vditor-table-scroll";
            wrap.setAttribute("tabindex", "0");
            table.replaceWith(wrap);
            wrap.appendChild(table);
        });

        // 1a. 统一将预览区所有 .language-math（含 pre > code 与表格内公式）转为 .cb-math[data-tex]
        transformPreviewMathNodes(tpl.content, document);

        // 1b. 对所有预览图片应用 `alt|尺寸` 语法（如 |320, |50%, |sm|center）
        tpl.content.querySelectorAll("img").forEach(applyImageSizingToElement);

        // 1c. 独立段落图片预览同步升级为 <figure> + 可选 <figcaption>（与前台效果一致）
        Array.from(tpl.content.querySelectorAll("p")).forEach(function (p) {
            if (p.closest("table, figure, pre, code")) return;
            var imgs = p.querySelectorAll("img");
            if (imgs.length !== 1) return;
            var clone = p.cloneNode(true);
            clone.querySelectorAll("img").forEach(function (n) { n.remove(); });
            if ((clone.textContent || "").trim() !== "" || clone.children.length > 0) return;

            var img = imgs[0];
            var align = "center";
            if (img.classList.contains("cb-image--left") || img.classList.contains("cb-img-align-left")) {
                align = "left";
            } else if (img.classList.contains("cb-image--right") || img.classList.contains("cb-img-align-right")) {
                align = "right";
            } else if (img.classList.contains("cb-image--full") || img.classList.contains("cb-img-w-100")) {
                align = "full";
            }
            var isCard = img.classList.contains("cb-image--card");
            var widthClasses = Array.from(img.classList).filter(function (cls) {
                return /^cb-img-w-(?:25|33|50|67|75|100)$/.test(cls);
            });
            ["cb-img-align-left", "cb-img-align-center", "cb-img-align-right", "cb-image--left", "cb-image--center", "cb-image--right", "cb-image--full", "cb-image--card"].forEach(function (cls) {
                img.classList.remove(cls);
            });
            widthClasses.forEach(function (cls) { img.classList.remove(cls); });
            img.classList.add("cb-image-img");

            var fig = document.createElement("figure");
            fig.className = "media-image-wrapper cb-image cb-image--" + align + " format-" + (align === "center" ? "centered" : align) + (widthClasses.length ? (" " + widthClasses.join(" ")) : "") + (isCard ? " cb-image--card" : "");
            fig.appendChild(img);
            var titleCap = (img.getAttribute("title") || "").trim();
            if (titleCap) {
                var cap = document.createElement("figcaption");
                cap.className = "media-caption";
                cap.textContent = titleCap;
                fig.appendChild(cap);
            }
            p.replaceWith(fig);
        });

        var wrapperDiv = document.createElement("div");
        wrapperDiv.className = "cb-markdown-body";
        while (tpl.content.firstChild) {
            wrapperDiv.appendChild(tpl.content.firstChild);
        }
        tpl.content.appendChild(wrapperDiv);

        // 2. 同时拦截 Lute sv 输出的 div.language-mermaid 与 pre > code.language-mermaid，
        //    注意：tpl.content 是游离 DocumentFragment，不能检查 node.isConnected（恒为 false），
        //    改用 node.parentNode 与 .cb-vditor-mermaid-host 祖先校验，彻底阻止 Vditor 拉取旧版 11.6.0。
        var mermaidNodes = Array.from(
            tpl.content.querySelectorAll("div.language-mermaid, pre > code.language-mermaid, .language-mermaid")
        );
        mermaidNodes.forEach(function (node) {
            if (!node.parentNode || (node.closest && node.closest(".cb-vditor-mermaid-host"))) return;
            var target = (node.tagName === "CODE" && node.parentElement && node.parentElement.tagName === "PRE")
                ? node.parentElement
                : node;
            if (!target.parentNode) return;
            var rawCode = (node.textContent || "").trim();
            var host = document.createElement("div");
            host.className = "cb-vditor-mermaid-host";
            host.setAttribute("data-cb-vditor-mermaid", rawCode);
            host.setAttribute("data-theme", theme);

            var cacheKey = theme + "::" + rawCode;
            if (svgCache && svgCache.has(cacheKey)) {
                host.innerHTML = svgCache.get(cacheKey);
                host.setAttribute("data-cb-mermaid-rendered-theme", theme);
            } else {
                var fallbackPre = document.createElement("pre");
                fallbackPre.className = "cb-vditor-mermaid-src";
                var fallbackCode = document.createElement("code");
                fallbackCode.textContent = rawCode;
                fallbackPre.appendChild(fallbackCode);
                host.appendChild(fallbackPre);
            }
            target.replaceWith(host);
        });

        return tpl.innerHTML;
    }

    class BoundVditorMarkdownWidget {
        constructor(root, name, parentCapabilities) {
            this.root = root;
            this.input = root.querySelector('textarea[name="' + name + '"]');
            if (!this.input) {
                throw new Error('No textarea found with name "' + name + '"');
            }
            this.editorEl = root.querySelector("[data-cb-vditor-editor]");
            this.statusEl = root.querySelector("[data-cb-vditor-status]");
            this.idForLabel = this.input.id;
            this.parentCapabilities = parentCapabilities || new Map();
            this.editor = null;
            this.ready = false;
            this.pendingValue = this.input.value || "";
            this._mermaidSvgCache = new Map();
            this.mathTimer = null;
            this._activeImgContext = null;
            this._imgToolbarEl = null;
            this._chooserOpening = false;
            this._pendingUploads = 0;
            this._initialModeResolution = null;
            this.currentMode = DEFAULT_EDIT_MODE;
            this._modeGuardBound = false;
            this._programmaticSvFallback = false;
            this.root._cbVditorWidget = this;

            this._initVditor();
        }

        _setStatus(msg, level) {
            if (!this.statusEl) return;
            if (!msg) {
                this.statusEl.hidden = true;
                this.statusEl.textContent = "";
                this.statusEl.classList.remove("is-error");
                this.statusEl.classList.remove("is-warning");
                return;
            }
            var isError = level === true || level === "error";
            var isWarning = level === "warning";
            this.statusEl.hidden = false;
            this.statusEl.textContent = msg;
            this.statusEl.classList.toggle("is-error", isError);
            this.statusEl.classList.toggle("is-warning", isWarning);
        }

        _adjustLocalPendingUploads(delta) {
            this._pendingUploads = Math.max(0, (this._pendingUploads || 0) + delta);
            if (!this.root) return;
            if (this._pendingUploads > 0) {
                this.root.setAttribute("data-cb-vditor-uploading", "true");
            } else {
                this.root.removeAttribute("data-cb-vditor-uploading");
            }
        }

        _closeEditModeMenu() {
            if (!this.editorEl || typeof this.editorEl.querySelector !== "function") return;
            var editModeBtn = this.editorEl.querySelector('.vditor-toolbar button[data-type="edit-mode"]');
            var parent = editModeBtn && editModeBtn.parentElement;
            var hint = parent && typeof parent.querySelector === "function" ? parent.querySelector(".vditor-hint") : null;
            if (hint && hint.style) {
                hint.style.display = "none";
            }
        }

        _evaluateModeSwitch(targetMode) {
            var normalized = normalizeEditMode(targetMode);
            if (this._programmaticSvFallback && normalized === DEFAULT_EDIT_MODE) {
                return {
                    allowed: true,
                    mode: DEFAULT_EDIT_MODE,
                    reason: "",
                    check: { safe: true, reasons: [], labels: [], message: "" }
                };
            }
            if (this._pendingUploads > 0) {
                return {
                    allowed: false,
                    mode: this.currentMode,
                    reason: "图片或媒体资源上传中，暂不可切换编辑模式，请等待完成后重试。",
                    check: null
                };
            }
            if (!normalized) {
                return {
                    allowed: false,
                    mode: this.currentMode,
                    reason: "当前后台仅支持分屏预览（SV）与即时渲染（IR）模式，已禁用所见即所得（WYSIWYG）。",
                    check: null
                };
            }
            if (normalized === "ir") {
                var currentMd = this.ready && this.editor && typeof this.editor.getValue === "function"
                    ? this.editor.getValue()
                    : this.input.value;
                var check = canSwitchToIrMode(currentMd);
                if (!check.safe) {
                    return {
                        allowed: false,
                        mode: DEFAULT_EDIT_MODE,
                        reason: check.message,
                        check: check
                    };
                }
            }
            return {
                allowed: true,
                mode: normalized,
                reason: "",
                check: { safe: true, reasons: [], labels: [], message: "" }
            };
        }

        _handleModeSwitchAttempt(targetMode, event) {
            var decision = this._evaluateModeSwitch(targetMode);
            if (!decision.allowed) {
                if (event) {
                    if (typeof event.preventDefault === "function") event.preventDefault();
                    if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
                    if (typeof event.stopPropagation === "function") event.stopPropagation();
                }
                this._closeEditModeMenu();
                this._setStatus(decision.reason, "warning");
                return decision;
            }

            var self = this;
            var skipPrefSave = Boolean(this._programmaticSvFallback);
            if (skipPrefSave) {
                // 程序化回落由 _forceFallbackToSv 亲自校验切换结果并管理模式与同步状态
                return decision;
            }
            this.currentMode = decision.mode;
            writePreferredVditorMode(decision.mode);
            if (this.statusEl && this.statusEl.classList && this.statusEl.classList.contains("is-warning")) {
                this._setStatus("", false);
            }
            // 模式切换由 Vditor 官方逻辑完成，下一帧复核实际模式并强制同步 textarea
            setTimeout(function () {
                if (self.editor && typeof self.editor.getCurrentMode === "function") {
                    var liveMode = normalizeEditMode(self.editor.getCurrentMode());
                    if (liveMode) self.currentMode = liveMode;
                }
                if (self.ready && self.editor && typeof self.editor.getValue === "function") {
                    self._syncToTextarea(self.editor.getValue());
                }
                if (self.currentMode === "sv") {
                    self._scheduleMermaidPreview();
                    self._schedulePreviewMath();
                }
            }, 0);
            return decision;
        }

        /**
         * 程序化安全回落至 SV 模式：不覆盖用户的 localStorage 偏好，且不受上传中锁阻塞。
         * 仅在确认编辑器实际切换到 SV 模式后返回 true，否则保持真实模式并返回 false。
         */
        _forceFallbackToSv(reasonMessage) {
            var svBtn = this.editorEl && typeof this.editorEl.querySelector === "function"
                ? this.editorEl.querySelector('.vditor-toolbar button[data-mode="sv"]')
                : null;
            var clicked = false;
            this._programmaticSvFallback = true;
            try {
                if (svBtn && typeof svBtn.click === "function") {
                    svBtn.click();
                    clicked = true;
                } else if (svBtn && this.editorEl && typeof this.editorEl.dispatchEvent === "function") {
                    this.editorEl.dispatchEvent({ type: "click", target: svBtn });
                    clicked = true;
                }
            } finally {
                this._programmaticSvFallback = false;
            }

            var hasLiveModeGetter = Boolean(this.editor && typeof this.editor.getCurrentMode === "function");
            var liveMode = hasLiveModeGetter ? normalizeEditMode(this.editor.getCurrentMode()) : null;
            var switchedToSv = false;

            if (hasLiveModeGetter) {
                if (liveMode === DEFAULT_EDIT_MODE) {
                    switchedToSv = true;
                } else if (liveMode) {
                    this.currentMode = liveMode;
                }
            } else if (clicked) {
                switchedToSv = true;
            }

            if (switchedToSv) {
                this.currentMode = DEFAULT_EDIT_MODE;
                if (reasonMessage) {
                    this._setStatus(reasonMessage, "warning");
                }
                this._scheduleMermaidPreview();
                this._schedulePreviewMath();
                return true;
            }
            return false;
        }

        _bindEditModeGuard() {
            if (!this.editorEl || this._modeGuardBound) return;
            this._modeGuardBound = true;
            var self = this;

            if (typeof this.editorEl.querySelectorAll === "function") {
                this.editorEl.querySelectorAll('.vditor-toolbar button[data-mode="wysiwyg"]').forEach(function (btn) {
                    btn.hidden = true;
                    btn.disabled = true;
                    btn.setAttribute("aria-hidden", "true");
                });
            }

            var onPointerAttempt = function (e) {
                var target = e && e.target;
                if (!target || typeof target.closest !== "function") return;
                var modeBtn = target.closest('.vditor-toolbar button[data-mode]');
                if (modeBtn) {
                    var requested = modeBtn.getAttribute("data-mode");
                    self._handleModeSwitchAttempt(requested, e);
                    return;
                }
                var toggleBtn = target.closest('.vditor-toolbar button[data-type="edit-mode"]');
                if (toggleBtn && self._pendingUploads > 0) {
                    if (typeof e.preventDefault === "function") e.preventDefault();
                    if (typeof e.stopImmediatePropagation === "function") e.stopImmediatePropagation();
                    if (typeof e.stopPropagation === "function") e.stopPropagation();
                    self._setStatus("图片或媒体资源上传中，暂不可切换编辑模式，请等待完成后重试。", "warning");
                }
            };

            // 在捕获阶段拦截，确保不安全切换在 Vditor 内部切换回调执行前被阻止
            this.editorEl.addEventListener("click", onPointerAttempt, true);
            this.editorEl.addEventListener("touchend", onPointerAttempt, true);

            this.editorEl.addEventListener("keydown", function (e) {
                if (!e || !(e.ctrlKey || e.metaKey) || !e.altKey || e.shiftKey) return;
                var code = e.code;
                if (code === "Digit7") {
                    self._handleModeSwitchAttempt("wysiwyg", e);
                } else if (code === "Digit8") {
                    self._handleModeSwitchAttempt("ir", e);
                } else if (code === "Digit9") {
                    self._handleModeSwitchAttempt("sv", e);
                }
            }, true);
        }

        _insertInlineHtmlSafely(snippet) {
            if (!snippet || !this.ready || !this.editor) return false;
            var win = getActiveWindow();
            var beforeVal = this.editor.getValue();
            var initialSelection = typeof this.editor.getSelection === "function" ? String(this.editor.getSelection() || "") : "";
            var applied = false;
            var mode = typeof this.editor.getCurrentMode === "function"
                ? (normalizeEditMode(this.editor.getCurrentMode()) || this.currentMode)
                : this.currentMode;

            if (mode === "ir" && typeof this.editor.insertMD === "function") {
                var deleted = false;
                var afterDeleteVal = beforeVal;
                try {
                    if (initialSelection && typeof this.editor.deleteValue === "function") {
                        this.editor.deleteValue();
                        deleted = true;
                        afterDeleteVal = this.editor.getValue();
                    }
                    this.editor.insertMD(snippet);
                    var afterIrVal = this.editor.getValue();
                    if (deleted && afterIrVal === afterDeleteVal) {
                        if (typeof this.editor.setValue === "function") {
                            this.editor.setValue(beforeVal, true);
                        }
                        applied = false;
                    } else {
                        applied = deleted ? afterIrVal !== afterDeleteVal : afterIrVal !== beforeVal;
                    }
                } catch (_eIr) {
                    if (typeof this.editor.setValue === "function" && this.editor.getValue() !== beforeVal) {
                        this.editor.setValue(beforeVal, true);
                    }
                    applied = false;
                }
            }

            if (applied) {
                this._syncToTextarea(this.editor.getValue());
                return true;
            }

            if (!applied) {
                var editableEl = this._findVisibleEditableEl() || (this.editorEl && this.editorEl.querySelector ? this.editorEl.querySelector(".vditor-sv") : null);
                if (editableEl && win && win.DataTransfer && win.ClipboardEvent && typeof win.getSelection === "function") {
                    try {
                        var sel = win.getSelection();
                        if (sel && sel.rangeCount > 0 && editableEl.contains(sel.anchorNode)) {
                            var dt = new win.DataTransfer();
                            dt.setData("text/plain", snippet);
                            editableEl.dispatchEvent(new win.ClipboardEvent("paste", {
                                clipboardData: dt,
                                bubbles: true,
                                cancelable: true
                            }));
                            applied = this.editor.getValue() !== beforeVal;
                        }
                    } catch (_ePaste) {
                        applied = false;
                    }
                }
            }

            if (!applied) {
                var selectedText = initialSelection || (typeof this.editor.getSelection === "function" ? String(this.editor.getSelection() || "") : "");
                if (selectedText) {
                    // 禁止在全文中盲目替换首个匹配项，避免误改标题、代码块或链接中的重复文本
                    this._setStatus("未能定位当前选区，未修改正文；请在编辑区内重新选中目标文本后重试。", "warning");
                    return false;
                }
                if (typeof this.editor.setValue === "function") {
                    var sep = beforeVal && !/\s$/.test(beforeVal) ? " " : "";
                    this.editor.setValue(beforeVal + sep + snippet, true);
                    applied = true;
                }
            }

            if (applied) {
                this._syncToTextarea(this.editor.getValue());
            }
            return applied;
        }

        _applySemanticColor(colorOrClass) {
            if (!this.ready || !this.editor) return null;
            if (!normalizeSemanticColorClass(colorOrClass)) return null;
            var selected = typeof this.editor.getSelection === "function" ? String(this.editor.getSelection() || "") : "";
            var wrapped = wrapSemanticColor(selected, colorOrClass);
            if (!wrapped) {
                this._setStatus("暂不支持对行内代码、代码块或裸链接直接套用语义色，请选中普通正文文本。", "warning");
                return null;
            }
            return this._insertInlineHtmlSafely(wrapped) ? wrapped : null;
        }

        _clearSemanticColor() {
            if (!this.ready || !this.editor) return null;
            var selected = typeof this.editor.getSelection === "function" ? String(this.editor.getSelection() || "") : "";
            if (!selected) {
                this._setStatus("请先选中已着色的语义文本，再点击清除语义色。", "warning");
                return null;
            }
            var cleaned = stripSemanticColorWrapper(selected);
            if (cleaned === selected) {
                this._setStatus("所选文本未包含语义色标记。", false);
                return cleaned;
            }
            this._insertInlineHtmlSafely(cleaned);
            return cleaned;
        }

        _buildSemanticColorToolbar() {
            var self = this;
            var items = SEMANTIC_COLOR_ITEMS.map(function (item) {
                return {
                    name: "cb-semantic-" + item.key,
                    tipPosition: "n",
                    tip: item.label,
                    className: "cb-vditor-semantic-option",
                    icon: '<span class="cb-vditor-semantic-item"><span class="cb-vditor-semantic-swatch cb-vditor-semantic-swatch--' + item.key + '"></span><span>' + item.label + "</span></span>",
                    click: function () {
                        self._applySemanticColor(item.className);
                    }
                };
            });
            items.push({
                name: "cb-semantic-clear",
                tipPosition: "n",
                tip: "清除选中文本的语义强调色",
                className: "cb-vditor-semantic-option",
                icon: '<span class="cb-vditor-semantic-item"><span class="cb-vditor-semantic-swatch cb-vditor-semantic-swatch--clear"></span><span>清除语义色</span></span>',
                click: function () {
                    self._clearSemanticColor();
                }
            });
            return {
                name: "cb-semantic-color",
                tipPosition: "n",
                tip: "语义强调色（昼夜自适应五色）",
                className: "cb-vditor-semantic-color-btn",
                icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="M8 2.2 4.2 12h1.6l.9-2.4h2.6l.9 2.4h1.6L8 2.2zm-.8 5.9L8 5.9l.8 2.2H7.2zM2 13.2h12v1.3H2v-1.3z"/></svg>',
                toolbar: items
            };
        }

        _syncToTextarea(val) {
            // Wagtail 自动保存会读取隐藏 textarea，不能让上传中临时占位符进入草稿版本
            var clean = stripTransientUploadTokens(val);
            if (this.input.value === clean) return;
            this.input.value = clean;
            dispatchTextareaEvents(this.input);
        }

        _replaceTokenInEditor(token, replacement) {
            var current = this.ready && this.editor ? this.editor.getValue() : this.input.value;
            var updated = current.replace(token, replacement);
            if (this.ready && this.editor && updated !== current) {
                this.editor.setValue(updated, true);
            }
            this._syncToTextarea(updated);
        }

        _insertMarkdownSnippet(snippet) {
            if (!snippet || !this.ready || !this.editor) return;
            var before = this.editor.getValue();
            this.editor.insertValue("\n" + snippet + "\n");
            if (this.editor.getValue() === before) {
                var prefix = before && !before.endsWith("\n") ? "\n" : "";
                this.editor.setValue(before + prefix + snippet + "\n", true);
            }
            this._syncToTextarea(this.editor.getValue());
        }

        _openWagtailMediaChooser(kind) {
            var self = this;
            if (self._chooserOpening) return;
            var cfg = window.CB_EDITOR_CONFIG || {};
            var chooserUrl = kind === "image"
                ? (self.input.dataset.imageChooserUrl || cfg.imageChooserUrl || "/admin/images/chooser/")
                : (self.input.dataset.documentChooserUrl || cfg.documentChooserUrl || "/admin/documents/chooser/");
            var resolveUrl = self.input.dataset.vditorMediaResolveUrl || cfg.mediaResolveUrl || "/admin/content-blocks/media-resolve/";
            var onloadHandlers = kind === "image"
                ? window.IMAGE_CHOOSER_MODAL_ONLOAD_HANDLERS
                : window.DOCUMENT_CHOOSER_MODAL_ONLOAD_HANDLERS;
            var responseKey = kind === "image" ? "imageChosen" : "documentChosen";

            if (typeof window.ModalWorkflow !== "function" || !onloadHandlers) {
                self._setStatus("Wagtail 媒体选择器尚未就绪，请刷新页面后重试。", true);
                return;
            }

            self._chooserOpening = true;
            var handled = false;
            var form = self.input.closest("form");
            bindFormSubmitGuard(form);
            var onChosen = function (chosenData) {
                self._chooserOpening = false;
                if (handled) return;
                handled = true;
                var pk = chosenData && chosenData.id;
                if (!pk) return;
                adjustPending(form, 1);
                self._adjustLocalPendingUploads(1);
                self._setStatus("正在关联受控媒体资源...", false);
                var reqUrl = resolveUrl + "?kind=" + encodeURIComponent(kind) + "&id=" + encodeURIComponent(String(pk));
                fetch(reqUrl, {
                    method: "GET",
                    credentials: "same-origin",
                    headers: { "Accept": "application/json" }
                })
                    .then(function (resp) {
                        return resp.json().then(function (data) {
                            return { ok: resp.ok, data: data };
                        });
                    })
                    .then(function (res) {
                        if (!res.ok || !res.data || !res.data.ok || !res.data.markdown) {
                            var msg = (res.data && res.data.error) || "无法解析媒体引用标识";
                            self._setStatus("关联失败: " + msg, true);
                            return;
                        }
                        self._insertMarkdownSnippet(res.data.markdown);
                        self._setStatus("已插入受控媒体引用 (" + res.data.asset_id.slice(0, 8) + "...)", false);
                        setTimeout(function () { self._setStatus("", false); }, 2500);
                    })
                    .catch(function (err) {
                        self._setStatus("获取媒体元数据失败: " + (err.message || "网络异常"), true);
                    })
                    .finally(function () {
                        adjustPending(form, -1);
                        self._adjustLocalPendingUploads(-1);
                    });
            };

            var responses = { chosen: onChosen };
            responses[responseKey] = onChosen;

            window.ModalWorkflow({
                url: chooserUrl,
                onload: onloadHandlers,
                responses: responses,
                onError: function () {
                    self._chooserOpening = false;
                }
            });
            // 若用户直接关闭弹窗未选用，弹窗关闭事件后恢复防重入锁
            setTimeout(function () { self._chooserOpening = false; }, 600);
        }

        _uploadFiles(files) {
            var self = this;
            var uploadUrl = self.input.dataset.vditorUploadUrl;
            var maxSize = parseInt(self.input.dataset.vditorMaxSize || "10485760", 10);
            var form = self.input.closest("form");
            bindFormSubmitGuard(form);

            if (!uploadUrl || !files || files.length === 0) return null;

            Array.from(files).forEach(function (file) {
                if (!file) return;
                if (file.size > maxSize) {
                    self._setStatus("图片大小超过允许上限，已取消上传: " + (file.name || "image"), true);
                    return;
                }
                var id = Math.random().toString(36).slice(2, 10);
                var token = "<!--cb-vditor-upload:" + id + "-->";
                if (self.ready && self.editor) {
                    self.editor.insertValue("\n" + token + "\n");
                    self._syncToTextarea(self.editor.getValue());
                }

                var fd = new FormData();
                fd.append("file", file, file.name || "pasted-image.png");
                adjustPending(form, 1);
                self._adjustLocalPendingUploads(1);
                self._setStatus("正在上传图片到作者受控图库...", false);

                fetch(uploadUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: { "X-CSRFToken": getCsrfToken(self.root) },
                    body: fd
                })
                    .then(function (resp) {
                        return resp.json().then(function (data) {
                            return { ok: resp.ok, data: data };
                        });
                    })
                    .then(function (res) {
                        if (!res.ok || !res.data || !res.data.ok) {
                            var errMsg = (res.data && res.data.error && res.data.error.message) || "图片上传失败";
                            self._replaceTokenInEditor(token, "");
                            self._setStatus("上传失败: " + errMsg, true);
                            return;
                        }
                        self._replaceTokenInEditor(token, res.data.markdown);
                        self._setStatus("图片已上传并关联受控网关 (" + res.data.asset_id.slice(0, 8) + "...)", false);
                        setTimeout(function () { self._setStatus("", false); }, 3000);
                    })
                    .catch(function (err) {
                        self._replaceTokenInEditor(token, "");
                        self._setStatus("图片上传网络异常: " + (err.message || "请重试"), true);
                    })
                    .finally(function () {
                        adjustPending(form, -1);
                        self._adjustLocalPendingUploads(-1);
                    });
            });

            return null;
        }

        _initVditor() {
            var self = this;
            var win = getActiveWindow();
            if (!win || typeof win.Vditor !== "function" || !this.editorEl) {
                return;
            }

            var dataset = this.input.dataset || {};
            var cdn = dataset.vditorCdn || "/static/vendor/vditor";
            var modeResolution = resolveInitialVditorMode(this.pendingValue, {
                datasetMode: dataset.vditorMode
            });
            this._initialModeResolution = modeResolution;
            this.currentMode = modeResolution.mode;
            var lang = dataset.vditorLocale || "zh_CN";
            var isDark = isDarkAdminTheme();

            try {
                this.editor = new win.Vditor(this.editorEl, {
                    cdn: cdn,
                    mode: modeResolution.mode,
                    lang: lang,
                    theme: isDark ? "dark" : "classic",
                    height: 460,
                    minHeight: 320,
                    value: this.pendingValue,
                    cache: { enable: false },
                    toolbarConfig: { pin: true },
                    toolbar: [
                        "headings",
                        "bold",
                        "italic",
                        "strike",
                        this._buildSemanticColorToolbar(),
                        "|",
                        "list",
                        "ordered-list",
                        "check",
                        "quote",
                        "line",
                        {
                            name: "cb-align-center",
                            tipPosition: "n",
                            tip: "插入居中对齐段落块 (::: align-center)",
                            className: "cb-vditor-align-center-btn",
                            icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor"><path d="M2 3h12v1.5H2V3zm2 3.5h8V8H4V6.5zM2 10h12v1.5H2V10zm3 3.5h6V15H5v-1.5z"/></svg>',
                            click: function () {
                                self._insertMarkdownSnippet("::: align-center\n居中内容\n:::");
                            }
                        },
                        {
                            name: "cb-align-right",
                            tipPosition: "n",
                            tip: "插入右对齐段落块 (::: align-right)",
                            className: "cb-vditor-align-right-btn",
                            icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor"><path d="M2 3h12v1.5H2V3zm4 3.5h8V8H6V6.5zM2 10h12v1.5H2V10zm5 3.5h7V15H7v-1.5z"/></svg>',
                            click: function () {
                                self._insertMarkdownSnippet("::: align-right\n右对齐内容\n:::");
                            }
                        },
                        "|",
                        "code",
                        "inline-code",
                        {
                            name: "cb-mermaid",
                            tipPosition: "n",
                            tip: "插入 Mermaid 流程图",
                            className: "cb-vditor-mermaid-btn",
                            icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor"><path d="M2 2h4v3H2V2zm8 0h4v3h-4V2zM6 11h4v3H6v-3zM4 5v2.5A1.5 1.5 0 0 0 5.5 9h5A1.5 1.5 0 0 0 12 7.5V5h-1v2.5a.5.5 0 0 1-.5.5h-5a.5.5 0 0 1-.5-.5V5H4zm4 4v2h1V9H8z"/></svg>',
                            click: function () {
                                if (!self.ready || !self.editor) return;
                                self.editor.insertValue('\n```mermaid\nflowchart LR\n  A["开始"] --> B["处理"] --> C["完成"]\n```\n');
                                self._syncToTextarea(self.editor.getValue());
                                self._scheduleMermaidPreview();
                            }
                        },
                        {
                            name: "cb-complex-table",
                            tipPosition: "n",
                            tip: "插入复杂表格模板（含跨行跨列、公式、代码与图片）",
                            className: "cb-vditor-table-btn",
                            icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor"><path d="M1 2a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H2a1 1 0 0 1-1-1V2zm1 3v3h4V5H2zm5 0v3h7V5H7zm-5 4v5h4V9H2zm5 0v5h7V9H7zM2 2v2h12V2H2z"/></svg>',
                            click: function () {
                                if (!self.ready || !self.editor) return;
                                // Vditor sv 的 insertValue 会把 HTML 转成 Markdown 而破坏合并单元格；
                                // 使用 text/plain paste（若选区在编辑器内）或 setValue 追加保留完整 HTML 复杂表格。
                                var tpl =
                                    '\n<table><thead>' +
                                    '<tr><th rowspan="2">模块</th><th colspan="3">支持能力演示</th></tr>' +
                                    '<tr><th>公式</th><th>代码高亮</th><th>插图（可用 |240 调尺寸）</th></tr>' +
                                    '</thead><tbody>' +
                                    '<tr><td rowspan="2">核心引擎</td>' +
                                    '<td>$E = mc^2$</td>' +
                                    '<td>\n```sql\nSELECT id, title FROM blog_blogpage;\n```\n</td>' +
                                    '<td>粘贴图片后可点右侧预览图快捷缩放（如 `![图注|240](asset://image/UUID)`）</td></tr>' +
                                    '<tr><td>$$\\sum_{i=1}^{n} x_i$$</td>' +
                                    '<td>`pip list`</td>' +
                                    '<td>支持 `|240`、`|320x180`、`|50%,center`</td></tr>' +
                                    '</tbody></table>\n';
                                var svEl = self.editorEl ? self.editorEl.querySelector(".vditor-sv") : null;
                                var beforeVal = self.editor.getValue();
                                var pasted = false;
                                if (svEl && window.DataTransfer && window.ClipboardEvent) {
                                    var sel = window.getSelection();
                                    if (sel && sel.rangeCount > 0 && svEl.contains(sel.anchorNode)) {
                                        var dt = new window.DataTransfer();
                                        dt.setData("text/plain", tpl);
                                        svEl.dispatchEvent(new window.ClipboardEvent("paste", {
                                            clipboardData: dt,
                                            bubbles: true,
                                            cancelable: true
                                        }));
                                        pasted = self.editor.getValue() !== beforeVal;
                                    }
                                }
                                if (!pasted) {
                                    var prefix = beforeVal && !beforeVal.endsWith("\n") ? "\n" : "";
                                    self.editor.setValue(beforeVal + prefix + tpl, true);
                                }
                                self._syncToTextarea(self.editor.getValue());
                            }
                        },
                        "link",
                        "table",
                        {
                            name: "cb-library-image",
                            tipPosition: "n",
                            tip: "从图库选择或上传图片",
                            className: "cb-vditor-image-chooser-btn",
                            icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor"><path d="M14 2H2a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V3a1 1 0 0 0-1-1zm0 10H2V4h12v8z"/><path d="M5.5 7.5a1 1 0 1 0 0-2 1 1 0 0 0 0 2zm7.5 3.5-3-3.5-2.5 2.8-1.5-1.6L3 11h10z"/></svg>',
                            click: function () {
                                self._openWagtailMediaChooser("image");
                            }
                        },
                        {
                            name: "cb-insert-document",
                            tipPosition: "n",
                            tip: "从文档库选择或上传附件",
                            className: "cb-vditor-doc-chooser-btn",
                            icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor"><path d="M4 1h5.5L13 4.5V14a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V2a1 1 0 0 1 1-1zm5 1.5V5h2.5L9 2.5zM5 8v1h6V8H5zm0 2.5v1h6v-1H5z"/></svg>',
                            click: function () {
                                self._openWagtailMediaChooser("document");
                            }
                        },
                        "|",
                        "undo",
                        "redo",
                        "|",
                        "edit-mode",
                        "fullscreen",
                        "preview",
                        "outline"
                    ],
                    preview: {
                        delay: 250,
                        markdown: {
                            breaks: true,
                            footnotes: true,
                            codeBlockPreview: true,
                            mathBlockPreview: true
                        },
                        hljs: { enable: true, style: isDark ? "github-dark" : "github", lineNumber: true },
                        math: { engine: "KaTeX", inlineDigit: true },
                        theme: {
                            current: isDark ? "dark" : "light",
                            path: cdn + "/dist/css/content-theme"
                        },
                        transform: function (htmlStr) {
                            return transformVditorPreviewHtml(htmlStr, self._mermaidSvgCache);
                        },
                        parse: function () {
                            self._schedulePreviewMath();
                        }
                    },
                    upload: {
                        accept: "image/*",
                        multiple: true,
                        handler: function (files) {
                            return self._uploadFiles(files);
                        }
                    },
                    input: function (value) {
                        self._syncToTextarea(value);
                        self._scheduleMermaidPreview();
                    },
                    blur: function (value) {
                        self._syncToTextarea(value);
                    },
                    after: function () {
                        self.ready = true;
                        self.root.classList.add("is-vditor-ready");
                        var liveEditor = self.editor;
                        if (liveEditor && self.pendingValue !== liveEditor.getValue()) {
                            liveEditor.setValue(self.pendingValue, true);
                        }
                        self._clearNonFullscreenInlineHeight();
                        self._lastFullscreenState = self._isVditorFullscreen();
                        self._bindEditModeGuard();
                        if (self._initialModeResolution && self._initialModeResolution.forcedFallback && self._initialModeResolution.message) {
                            self._setStatus(self._initialModeResolution.message, "warning");
                        }
                        self._initImageSizeToolbar();
                        self._observePreviewAndLayout();
                        self._scheduleMermaidPreview();
                        self._schedulePreviewMath();
                    }
                });
                this._clearNonFullscreenInlineHeight();
            } catch (err) {
                console.warn("Vditor init fallback to plain textarea:", err);
            }
        }

        _initImageSizeToolbar() {
            var self = this;
            var doc = getActiveDocument();
            if (!doc || !this.editorEl || this._imgToolbarEl) return;
            var bar = doc.createElement("div");
            bar.className = "cb-vditor-img-toolbar";
            bar.hidden = true;
            bar.innerHTML =
                '<span>调整选中图片尺寸：</span>' +
                '<button type="button" data-cb-img-spec="240">小图 240px</button>' +
                '<button type="button" data-cb-img-spec="480">中图 480px</button>' +
                '<button type="button" data-cb-img-spec="33%">33%</button>' +
                '<button type="button" data-cb-img-spec="50%">50%</button>' +
                '<button type="button" data-cb-img-spec="75%">75%</button>' +
                '<button type="button" data-cb-img-spec="full">100%</button>' +
                '<button type="button" data-cb-img-spec="md,left">左图右文</button>' +
                '<button type="button" data-cb-img-spec="md,center">居中</button>' +
                '<button type="button" data-cb-img-spec="md,right">右图左文</button>' +
                '<button type="button" data-cb-img-spec="md,left,card">左环绕+卡片</button>' +
                '<button type="button" data-cb-img-spec="">原图尺寸</button>' +
                '<button type="button" data-cb-img-close="1">关闭</button>';
            this.editorEl.insertAdjacentElement("afterend", bar);
            this._imgToolbarEl = bar;

            this.editorEl.addEventListener("click", function (e) {
                var img = e.target && e.target.closest ? e.target.closest(".vditor-preview img") : null;
                if (!img) return;
                var src = img.getAttribute("src") || "";
                var mGw = src.match(/\/media-gateway\/image\/([0-9a-fA-F-]{36})\/?/);
                var matchUrl = mGw ? ("asset://image/" + mGw[1]) : src;
                self._activeImgContext = {
                    matchUrl: matchUrl,
                    fallbackSrc: src
                };
                bar.hidden = false;
            });

            bar.addEventListener("click", function (e) {
                var closeBtn = e.target.closest("[data-cb-img-close]");
                if (closeBtn) {
                    bar.hidden = true;
                    self._activeImgContext = null;
                    return;
                }
                var btn = e.target.closest("[data-cb-img-spec]");
                if (!btn || !self._activeImgContext || !self.ready || !self.editor) return;
                var spec = btn.getAttribute("data-cb-img-spec") || "";
                self._applyImageResizeInMarkdown(self._activeImgContext, spec);
            });
        }

        _applyImageResizeInMarkdown(ctx, spec) {
            var self = this;
            var md = this.editor.getValue();
            var urls = [ctx.matchUrl, ctx.fallbackSrc].filter(Boolean);
            var updated = md;
            var replaced = false;

            for (var i = 0; i < urls.length; i++) {
                var escapedUrl = urls[i].replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
                var re = new RegExp("!\\[([^\\]]*)\\]\\(" + escapedUrl + "\\)", "i");
                if (re.test(updated)) {
                    updated = updated.replace(re, function (_all, rawAlt) {
                        var parsed = parseImageAltAndAttrs(rawAlt);
                        var cleanAlt = parsed.attrs ? parsed.alt : rawAlt;
                        var newAlt = spec ? (cleanAlt ? (cleanAlt + "|" + spec) : ("|" + spec)) : cleanAlt;
                        return "![" + newAlt + "](" + urls[i] + ")";
                    });
                    replaced = true;
                    break;
                }
            }

            if (replaced && updated !== md) {
                this.editor.setValue(updated, true);
                this._syncToTextarea(updated);
                this._setStatus(spec ? ("已调整图片显示规格为: " + spec) : "已恢复图片原始尺寸", false);
                setTimeout(function () { self._setStatus("", false); }, 2500);
            } else {
                this._setStatus("未在 Markdown 源码中找到对应 ![...](...) 语法（若为原生 <img> 请直接修改 width 属性）", true);
            }
        }

        _observePreviewAndLayout() {
            var self = this;
            var win = getActiveWindow();
            var doc = getActiveDocument();
            if (!win || !win.MutationObserver || !doc || !this.editorEl) return;

            var previewObserver = new win.MutationObserver(function () {
                self._scheduleMermaidPreview();
                self._schedulePreviewMath();
                self._updateFullscreenBounds();
            });
            previewObserver.observe(this.editorEl, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });

            var themeObserver = new win.MutationObserver(function () {
                if (!self.editor || typeof self.editor.setTheme !== "function") return;
                var dark = isDarkAdminTheme();
                self.editor.setTheme(dark ? "dark" : "classic", dark ? "dark" : "light");
                self._renderMermaidHosts();
            });
            if (doc.documentElement) {
                themeObserver.observe(doc.documentElement, { attributes: true, attributeFilter: ["class", "data-theme"] });
            }

            var layoutObserver = null;
            if (typeof win.ResizeObserver === "function") {
                layoutObserver = new win.ResizeObserver(function () {
                    if (!self.root.isConnected) {
                        layoutObserver.disconnect();
                        syncBodyFullscreenLock();
                        return;
                    }
                    self._updateFullscreenBounds(true);
                });
                var mainEl = doc.getElementById("main");
                var headerEl = mainEl && mainEl.querySelector(".w-slim-header");
                var sidebarEl = doc.querySelector(".sidebar");
                if (mainEl) layoutObserver.observe(mainEl);
                if (headerEl) layoutObserver.observe(headerEl);
                if (sidebarEl) layoutObserver.observe(sidebarEl);
            }

            this._onWindowResize = function () {
                if (!self.root.isConnected) {
                    win.removeEventListener("resize", self._onWindowResize);
                    previewObserver.disconnect();
                    themeObserver.disconnect();
                    if (layoutObserver) layoutObserver.disconnect();
                    if (self.mathTimer) {
                        clearTimeout(self.mathTimer);
                        self.mathTimer = null;
                    }
                    syncBodyFullscreenLock();
                    return;
                }
                self._updateFullscreenBounds(true);
            };
            win.addEventListener("resize", this._onWindowResize);
        }

        _getVditorRoot() {
            if (!this.editorEl) return null;
            return this.editorEl.classList && this.editorEl.classList.contains("vditor")
                ? this.editorEl
                : (typeof this.editorEl.querySelector === "function" ? this.editorEl.querySelector(".vditor") : null);
        }

        _isVditorFullscreen(vditorRoot) {
            var root = vditorRoot || this._getVditorRoot() || this.editorEl;
            return !!(root && root.classList && root.classList.contains("vditor--fullscreen"));
        }

        _clearNonFullscreenInlineHeight(vditorRoot) {
            var resolvedRoot = vditorRoot || this._getVditorRoot();
            var targets = [];
            if (resolvedRoot) targets.push(resolvedRoot);
            if (this.editorEl && this.editorEl !== resolvedRoot) targets.push(this.editorEl);
            for (var i = 0; i < targets.length; i++) {
                var el = targets[i];
                if (!el || !el.style) continue;
                if (el.classList && el.classList.contains("vditor--fullscreen")) continue;
                if (typeof el.style.removeProperty === "function") {
                    el.style.removeProperty("height");
                }
                el.style.height = "";
            }
        }

        _updateFullscreenBounds(forceGeometry) {
            if (!this.editorEl) return;
            var vditorRoot = this._getVditorRoot();
            if (!vditorRoot) return;
            var isFs = vditorRoot.classList.contains("vditor--fullscreen");
            if (!isFs) {
                if (this._lastFullscreenState !== false) {
                    this._lastFullscreenState = false;
                    vditorRoot.style.removeProperty("--cb-vditor-fullscreen-top");
                    vditorRoot.style.removeProperty("--cb-vditor-fullscreen-left");
                    vditorRoot.style.removeProperty("--cb-vditor-fullscreen-width");
                    vditorRoot.style.removeProperty("--cb-vditor-fullscreen-height");
                    this._clearNonFullscreenInlineHeight(vditorRoot);
                    syncBodyFullscreenLock();
                }
                return;
            }
            if (this._lastFullscreenState === true && !forceGeometry) return;
            this._lastFullscreenState = isFs;
            syncBodyFullscreenLock();
            var b = getAdminFullscreenBounds();
            vditorRoot.style.setProperty("--cb-vditor-fullscreen-top", b.top + "px");
            vditorRoot.style.setProperty("--cb-vditor-fullscreen-left", b.left + "px");
            vditorRoot.style.setProperty("--cb-vditor-fullscreen-width", b.width + "px");
            vditorRoot.style.setProperty("--cb-vditor-fullscreen-height", b.height + "px");
        }

        _scheduleMermaidPreview() {
            var self = this;
            if (this.mermaidTimer) clearTimeout(this.mermaidTimer);
            this.mermaidTimer = setTimeout(function () {
                self._renderMermaidHosts();
            }, 180);
        }

        _schedulePreviewMath() {
            var self = this;
            if (this.mathTimer) clearTimeout(this.mathTimer);
            this.mathTimer = setTimeout(function () {
                self.mathTimer = null;
                self._renderPreviewMath();
            }, 60);
        }

        _renderPreviewMath() {
            var win = getActiveWindow();
            if (!this.editorEl || !win || typeof win.renderContentMath !== "function") return 0;
            if (this.root && this.root.isConnected === false) return 0;
            var previewRoot = this.editorEl.querySelector(".vditor-preview .vditor-reset") ||
                this.editorEl.querySelector(".vditor-preview");
            if (!previewRoot || typeof previewRoot.querySelectorAll !== "function") return 0;

            var pending = Array.from(previewRoot.querySelectorAll(".cb-math[data-tex]")).filter(function (node) {
                return (
                    !node.getAttribute("data-math-rendered") &&
                    !node.getAttribute("data-cb-math-dispatched") &&
                    (!node.closest || !node.closest(".vditor-sv, .vditor-ir, .vditor-wysiwyg"))
                );
            });
            if (pending.length === 0) return 0;

            pending.forEach(function (node) {
                node.setAttribute("data-cb-math-dispatched", "1");
            });
            try {
                win.renderContentMath(previewRoot);
            } catch (err) {
                console.warn("Vditor preview math render error:", err);
            }
            return pending.length;
        }

        _renderMermaidHosts() {
            var self = this;
            if (!this.editorEl || !window.CBMermaidRenderer) return;
            var theme = isDarkAdminTheme() ? "dark" : "default";
            var hosts = Array.from(this.editorEl.querySelectorAll(".cb-vditor-mermaid-host[data-cb-vditor-mermaid]")).filter(function (h) {
                return (
                    h.getAttribute("data-cb-mermaid-rendered-theme") !== theme &&
                    h.getAttribute("data-cb-mermaid-rendering-theme") !== theme
                );
            });
            if (hosts.length === 0) return;

            hosts.forEach(function (host) {
                var code = (host.getAttribute("data-cb-vditor-mermaid") || "").trim();
                if (!code) return;
                var cacheKey = theme + "::" + code;
                if (self._mermaidSvgCache.has(cacheKey)) {
                    host.setAttribute("data-theme", theme);
                    host.setAttribute("data-cb-mermaid-rendered-theme", theme);
                    host.removeAttribute("data-cb-mermaid-rendering-theme");
                    host.innerHTML = self._mermaidSvgCache.get(cacheKey);
                    return;
                }

                host.setAttribute("data-cb-mermaid-rendering-theme", theme);
                window.CBMermaidRenderer.render(code, theme).then(function (res) {
                    self._mermaidSvgCache.set(cacheKey, res.svgHtml);
                    if (!host.isConnected) return;
                    host.setAttribute("data-theme", res.theme);
                    host.setAttribute("data-cb-mermaid-rendered-theme", res.theme);
                    host.removeAttribute("data-cb-mermaid-rendering-theme");
                    host.innerHTML = "";
                    host.appendChild(res.svgNode);
                }).catch(function (err) {
                    if (!host.isConnected) return;
                    host.removeAttribute("data-cb-mermaid-rendering-theme");
                    var errEl = host.querySelector(".cb-vditor-mermaid-error");
                    if (!errEl) {
                        errEl = document.createElement("div");
                        errEl.className = "cb-vditor-mermaid-error";
                        host.appendChild(errEl);
                    }
                    errEl.textContent = "Mermaid 语法提示: " + (err.message || "请检查语法");
                });
            });
        }

        getValue() {
            if (this.ready && this.editor) {
                var val = stripTransientUploadTokens(this.editor.getValue());
                this.input.value = val;
                return val;
            }
            return stripTransientUploadTokens(this.input.value);
        }

        getState() {
            return this.getValue();
        }

        setState(val) {
            var strVal = val == null ? "" : String(val);
            this.pendingValue = strVal;
            this.input.value = strVal;

            var liveMode = this.ready && this.editor && typeof this.editor.getCurrentMode === "function"
                ? normalizeEditMode(this.editor.getCurrentMode())
                : null;
            var activeMode = liveMode || this.currentMode;

            // 先检查复杂语法并回落至 SV，再向编辑器写入正文，防止 IR 解析破坏源码
            if (activeMode === "ir") {
                var check = detectComplexMarkdownForIr(strVal);
                if (!check.safe) {
                    if (!this._forceFallbackToSv(check.message)) {
                        var deferredMsg = (check.message ? check.message + " " : "") +
                            "未能自动切换至分屏预览（SV）模式，已暂缓写入编辑器以避免即时渲染（IR）破坏源码；请手动切换到 SV 后再编辑。";
                        this._setStatus(deferredMsg, "warning");
                        return;
                    }
                }
            }

            if (this.ready && this.editor && this.editor.getValue() !== strVal) {
                this.editor.setValue(strVal, true);
            }
            this._syncToTextarea(this.ready && this.editor ? this.editor.getValue() : strVal);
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
            if (this.ready && this.editor && typeof this.editor.focus === "function") {
                this.editor.focus();
            } else {
                this.input.focus();
            }
        }

        _findLocateScrollContainer(editableEl) {
            var cur = editableEl;
            while (cur && this.editorEl && this.editorEl.contains(cur)) {
                var style = window.getComputedStyle ? window.getComputedStyle(cur) : null;
                var oy = style ? style.overflowY : "";
                if (
                    (oy === "auto" || oy === "scroll" || oy === "overlay") &&
                    cur.scrollHeight > cur.clientHeight + 2
                ) {
                    return cur;
                }
                if (cur === this.editorEl) break;
                cur = cur.parentElement;
            }
            return editableEl;
        }

        _findVisibleEditableEl() {
            if (!this.editorEl) return null;
            var selectors = [".vditor-sv", ".vditor-ir .vditor-reset", ".vditor-wysiwyg .vditor-reset"];
            for (var i = 0; i < selectors.length; i += 1) {
                var el = this.editorEl.querySelector(selectors[i]);
                if (!el) continue;
                var st = window.getComputedStyle ? window.getComputedStyle(el) : null;
                if (st && (st.display === "none" || st.visibility === "hidden")) continue;
                if (el.getClientRects && el.getClientRects().length > 0) return el;
            }
            return null;
        }

        _resolveTextMatchInSource(rawSource, opts) {
            var source = String(rawSource || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            if (!source) return null;

            var rawLines = source.split("\n");
            var linesMeta = [];
            var cursor = 0;
            for (var i = 0; i < rawLines.length; i += 1) {
                var lineText = rawLines[i];
                linesMeta.push({
                    index: i,
                    start: cursor,
                    end: cursor + lineText.length,
                    text: lineText
                });
                cursor += lineText.length + 1;
            }

            var targetLine = opts && typeof opts.line === "number" && isFinite(opts.line) && opts.line >= 1
                ? Math.floor(opts.line)
                : 0;
            var snippet = String((opts && opts.snippet) || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
            var heading = String((opts && opts.heading) || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();

            function lineIndexForOffset(off) {
                for (var li = 0; li < linesMeta.length; li += 1) {
                    if (off <= linesMeta[li].end) return li;
                }
                return Math.max(0, linesMeta.length - 1);
            }

            function searchNeedleInSlice(slice, baseOffset, needle) {
                if (!needle) return null;
                var exactIdx = slice.indexOf(needle);
                if (exactIdx !== -1) {
                    return { start: baseOffset + exactIdx, end: baseOffset + exactIdx + needle.length };
                }
                var collapsed = needle.replace(/\s+/g, " ").trim();
                if (collapsed.length >= 2 && collapsed.length <= 160) {
                    var escaped = collapsed.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/ /g, "\\s+");
                    try {
                        var re = new RegExp(escaped);
                        var m = re.exec(slice);
                        if (m) {
                            return { start: baseOffset + m.index, end: baseOffset + m.index + m[0].length };
                        }
                    } catch (_e) {
                        // ignore regex fallback failure
                    }
                }
                if (collapsed.length > 24) {
                    var prefix = collapsed.slice(0, 24);
                    var pIdx = slice.indexOf(prefix);
                    if (pIdx !== -1) {
                        return { start: baseOffset + pIdx, end: baseOffset + pIdx + prefix.length };
                    }
                }
                return null;
            }

            if (targetLine >= 1 && targetLine <= linesMeta.length) {
                var lineObj = linesMeta[targetLine - 1];
                var winStartIdx = Math.max(0, targetLine - 2);
                var winEndIdx = Math.min(linesMeta.length - 1, targetLine + 1);
                var winBase = linesMeta[winStartIdx].start;
                var winSlice = source.slice(winBase, linesMeta[winEndIdx].end);

                if (snippet) {
                    var winHit = searchNeedleInSlice(winSlice, winBase, snippet);
                    if (winHit) {
                        return {
                            start: winHit.start,
                            end: winHit.end,
                            lineIndex: lineIndexForOffset(winHit.start)
                        };
                    }
                }
                if (heading) {
                    var hWinHit = searchNeedleInSlice(winSlice, winBase, heading);
                    if (hWinHit) {
                        return {
                            start: hWinHit.start,
                            end: hWinHit.end,
                            lineIndex: lineIndexForOffset(hWinHit.start)
                        };
                    }
                }
                if (lineObj.text.trim()) {
                    return {
                        start: lineObj.start,
                        end: lineObj.end,
                        lineIndex: lineObj.index
                    };
                }
            }

            if (snippet) {
                var fullHit = searchNeedleInSlice(source, 0, snippet);
                if (fullHit) {
                    return {
                        start: fullHit.start,
                        end: fullHit.end,
                        lineIndex: lineIndexForOffset(fullHit.start)
                    };
                }
            }

            if (heading) {
                for (var hi = 0; hi < linesMeta.length; hi += 1) {
                    if (/^\s*#{1,6}\s+/.test(linesMeta[hi].text) && linesMeta[hi].text.indexOf(heading) !== -1) {
                        return {
                            start: linesMeta[hi].start,
                            end: linesMeta[hi].end,
                            lineIndex: hi
                        };
                    }
                }
                var hFullHit = searchNeedleInSlice(source, 0, heading);
                if (hFullHit) {
                    return {
                        start: hFullHit.start,
                        end: hFullHit.end,
                        lineIndex: lineIndexForOffset(hFullHit.start)
                    };
                }
            }

            if (targetLine >= 1 && targetLine <= linesMeta.length) {
                var fallbackLine = linesMeta[targetLine - 1];
                return {
                    start: fallbackLine.start,
                    end: fallbackLine.end,
                    lineIndex: fallbackLine.index
                };
            }

            return null;
        }

        _buildEditableDomTextIndex(editableEl) {
            var walker = document.createTreeWalker(editableEl, NodeFilter.SHOW_TEXT);
            var map = [];
            var cleanChars = [];
            var node;
            while ((node = walker.nextNode())) {
                var val = node.nodeValue || "";
                for (var i = 0; i < val.length; i += 1) {
                    var ch = val.charAt(i);
                    if (ch === "\u200b" || ch === "\ufeff" || ch === "\r") continue;
                    map.push({ node: node, offset: i });
                    cleanChars.push(ch);
                }
            }
            return { text: cleanChars.join(""), map: map };
        }

        _locateInDomPreview(opts) {
            if (!this.editorEl) return null;
            var previewEl = this.editorEl.querySelector(".vditor-preview");
            if (!previewEl) return null;
            var st = window.getComputedStyle ? window.getComputedStyle(previewEl) : null;
            if (st && (st.display === "none" || st.visibility === "hidden")) return null;
            var needle = String((opts && (opts.snippet || opts.heading)) || "").replace(/\s+/g, " ").trim();
            if (!needle) return null;
            var nodes = previewEl.querySelectorAll("h1, h2, h3, h4, h5, h6, p, li, blockquote, pre, td, th");
            for (var i = 0; i < nodes.length; i += 1) {
                var txt = String(nodes[i].textContent || "").replace(/\s+/g, " ").trim();
                if (txt && txt.indexOf(needle) !== -1) {
                    var pRect = previewEl.getBoundingClientRect();
                    var nRect = nodes[i].getBoundingClientRect();
                    previewEl.scrollTop = Math.max(0, previewEl.scrollTop + (nRect.top - pRect.top) - Math.round(pRect.height * 0.3));
                    return nodes[i];
                }
            }
            return null;
        }

        /**
         * 100% 只读段落/行号定位：仅滚动 Vditor 内部滚动容器、设置选区与聚焦，
         * 绝不调用 setValue / setState / insertValue，不修改正文内容。
         */
        locateText(opts) {
            var options = opts && typeof opts === "object" ? opts : {};
            var source = this.ready && this.editor ? this.editor.getValue() : this.input.value;
            var match = this._resolveTextMatchInSource(source, options);

            if (!this.ready || !this.editor) {
                try {
                    this.input.focus({ preventScroll: true });
                } catch (_e) {
                    this.input.focus();
                }
                if (!match) {
                    return { matched: false, mode: "textarea" };
                }
                try {
                    if (typeof this.input.setSelectionRange === "function") {
                        this.input.setSelectionRange(match.start, Math.max(match.start, match.end));
                    }
                } catch (_e2) {
                    // ignore selection errors
                }
                var totalLines = Math.max(1, String(source || "").split("\n").length);
                if (this.input.scrollHeight > this.input.clientHeight) {
                    var ratio = match.lineIndex / totalLines;
                    this.input.scrollTop = Math.max(0, Math.round(ratio * this.input.scrollHeight - this.input.clientHeight * 0.3));
                }
                return { matched: true, mode: "textarea", targetEl: this.input };
            }

            var editableEl = this._findVisibleEditableEl();
            if (!editableEl) {
                var previewHit = this._locateInDomPreview(options);
                if (previewHit) {
                    return { matched: true, mode: "vditor-preview", targetEl: previewHit };
                }
                this.focus();
                return { matched: false, mode: "vditor" };
            }

            if (!match) {
                try {
                    editableEl.focus({ preventScroll: true });
                } catch (_e3) {
                    this.focus();
                }
                return { matched: false, mode: "vditor", targetEl: editableEl };
            }

            var domIdx = this._buildEditableDomTextIndex(editableEl);
            var domText = domIdx.text;
            var domMap = domIdx.map;
            var domStart = -1;
            var domEnd = -1;

            var normalizedSource = String(source || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            var matchedSlice = normalizedSource.slice(match.start, match.end);

            if (matchedSlice && domText) {
                var searchFrom = Math.max(0, match.start - 64);
                var nearIdx = domText.indexOf(matchedSlice, searchFrom);
                if (nearIdx !== -1 && nearIdx <= match.start + 128) {
                    domStart = nearIdx;
                    domEnd = nearIdx + matchedSlice.length;
                } else {
                    var anyIdx = domText.indexOf(matchedSlice);
                    if (anyIdx !== -1) {
                        domStart = anyIdx;
                        domEnd = anyIdx + matchedSlice.length;
                    }
                }
            }

            if (domStart === -1 && domText) {
                // 按换行计数回退定位对应行首
                var currentLine = 0;
                var pos = 0;
                while (currentLine < match.lineIndex && pos < domText.length) {
                    var nl = domText.indexOf("\n", pos);
                    if (nl === -1) break;
                    pos = nl + 1;
                    currentLine += 1;
                }
                if (currentLine === match.lineIndex && pos < domMap.length) {
                    var nextNl = domText.indexOf("\n", pos);
                    domStart = pos;
                    domEnd = nextNl === -1 ? domText.length : nextNl;
                }
            }

            if (domStart === -1 || domStart >= domMap.length) {
                try {
                    editableEl.focus({ preventScroll: true });
                } catch (_e4) {
                    this.focus();
                }
                return { matched: false, mode: "vditor", targetEl: editableEl };
            }

            var clampedEnd = Math.min(Math.max(domStart, domEnd), domMap.length);
            var startEntry = domMap[domStart];
            var endEntry = clampedEnd > domStart ? domMap[clampedEnd - 1] : startEntry;
            var endNodeOffset = clampedEnd > domStart ? (endEntry.offset + 1) : startEntry.offset;

            try {
                var range = document.createRange();
                range.setStart(startEntry.node, startEntry.offset);
                range.setEnd(endEntry.node, Math.min(endNodeOffset, (endEntry.node.nodeValue || "").length));

                var scrollContainer = this._findLocateScrollContainer(editableEl);
                var rangeRect = range.getBoundingClientRect();
                if ((!rangeRect || (rangeRect.height === 0 && rangeRect.width === 0)) && range.getClientRects) {
                    var rects = range.getClientRects();
                    if (rects && rects.length > 0) rangeRect = rects[0];
                }
                if (scrollContainer && rangeRect && (rangeRect.height > 0 || rangeRect.width > 0)) {
                    var boxRect = scrollContainer.getBoundingClientRect();
                    var delta = (rangeRect.top - boxRect.top) - Math.round(boxRect.height * 0.3);
                    scrollContainer.scrollTop = Math.max(0, scrollContainer.scrollTop + delta);
                }

                try {
                    editableEl.focus({ preventScroll: true });
                } catch (_e5) {
                    editableEl.focus();
                }

                var sel = window.getSelection ? window.getSelection() : null;
                if (sel) {
                    sel.removeAllRanges();
                    sel.addRange(range);
                }
                return { matched: true, mode: "vditor", targetEl: editableEl };
            } catch (_e6) {
                try {
                    editableEl.focus({ preventScroll: true });
                } catch (_e7) {
                    this.focus();
                }
                return { matched: false, mode: "vditor", targetEl: editableEl };
            }
        }

        setCapabilityOptions(capability, options) {
            var existing = this.parentCapabilities.get(capability);
            if (existing) Object.assign(existing, options);
        }
    }

    class VditorMarkdownWidgetAdapter {
        constructor(htmlTemplate) {
            this.html = htmlTemplate;
        }

        render(placeholder, name, id, initialState, parentCapabilities, options) {
            var renderedHtml = this.html.replace(/__NAME__/g, name).replace(/__ID__/g, id);
            var container = document.createElement("div");
            container.innerHTML = renderedHtml.trim();
            var root = container.firstElementChild;
            placeholder.replaceWith(root);
            if (options && options.attributes) {
                Object.keys(options.attributes).forEach(function (k) {
                    root.setAttribute(k, options.attributes[k]);
                });
            }
            // 先同步初始 Markdown 到 textarea，确保 _initVditor 首次解析模式偏好时即可执行 IR 复杂语法门禁
            var initialTextarea = root.querySelector('textarea[name="' + name + '"]');
            if (initialTextarea && initialState != null) {
                initialTextarea.value = String(initialState);
            }
            var widget = new BoundVditorMarkdownWidget(root, name, parentCapabilities);
            widget.setState(initialState);
            return widget;
        }

        getByName(name, container) {
            var root = container.querySelector("[data-cb-vditor-field]") || container;
            return new BoundVditorMarkdownWidget(root, name);
        }
    }

    var exported = {
        MODE_STORAGE_KEY: MODE_STORAGE_KEY,
        DEFAULT_EDIT_MODE: DEFAULT_EDIT_MODE,
        ALLOWED_EDIT_MODES: ALLOWED_EDIT_MODES.slice(),
        SEMANTIC_COLOR_ITEMS: SEMANTIC_COLOR_ITEMS.slice(),
        SEMANTIC_COLOR_MAP: Object.assign({}, SEMANTIC_COLOR_MAP),
        SEMANTIC_COLOR_CLASSES: SEMANTIC_COLOR_CLASSES.slice(),
        normalizeEditMode: normalizeEditMode,
        readPreferredVditorMode: readPreferredVditorMode,
        writePreferredVditorMode: writePreferredVditorMode,
        detectComplexMarkdownForIr: detectComplexMarkdownForIr,
        canSwitchToIrMode: canSwitchToIrMode,
        resolveInitialVditorMode: resolveInitialVditorMode,
        normalizeSemanticColorClass: normalizeSemanticColorClass,
        stripSemanticColorWrapper: stripSemanticColorWrapper,
        wrapSemanticColor: wrapSemanticColor,
        transformTableMath: transformTableMath,
        transformPreviewMathNodes: transformPreviewMathNodes,
        BoundVditorMarkdownWidget: BoundVditorMarkdownWidget,
        VditorMarkdownWidgetAdapter: VditorMarkdownWidgetAdapter
    };

    if (window) {
        window.CBVditorModeHelpers = exported;
        if (window.telepath && typeof window.telepath.register === "function") {
            window.telepath.register("content_blocks.widgets.VditorMarkdownWidget", VditorMarkdownWidgetAdapter);
        }
    }
    if (typeof module !== "undefined" && module.exports) {
        module.exports = exported;
    }
})(typeof window !== "undefined" ? window : globalThis);
