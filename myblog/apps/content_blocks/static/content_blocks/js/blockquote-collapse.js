(function () {
    "use strict";

    var BLOCKQUOTE_SELECTOR = [
        ".detail-body-section blockquote",
        ".blog-body-section blockquote",
        ".guide-main blockquote",
        ".project-body-section blockquote"
    ].join(", ");

    // UX-02 语义分级折叠规则：
    // 按首个非空逻辑行语义分类，导读说明始终展开，解析/例题/知识补充默认折叠，
    // 普通引用仅在去空白字符数达到阈值时折叠，避免基于像素高度的布局抖动。
    var LONG_QUOTE_CHAR_THRESHOLD = 600;
    var QUOTE_TITLE_MAX_LEN = 48;

    var EXAMPLE_PREFIX_RE = /^(?:例题解析|例题解答|解题过程|解题思路)(?=$|[\s:：（(【\[】\]）)])/;
    var ANALYSIS_PREFIX_RE = /^(?:答案与解析|答案及解析|参考答案|正确答案|答案解析|答案|解析|解答|思路|推导|证明)(?=$|[\s:：（(【\[】\]）)])/;
    var INTRO_PREFIX_RE = /^(?:文章导读|导读|本章导读|整理依据|编写说明|说明|注意事项|阅读提示|前言)(?=$|[\s:：（(【\[】\]）)])/;
    var INTRO_CONTINUE_RE = /^承接第[零〇一二三四五六七八九十百千两\d]+章(?=$|[\s:：])/;
    var SUPPLEMENT_PREFIX_RE = /^(?:知识补充|补充知识|知识拓展|拓展阅读|扩展阅读|延伸阅读|拓展|扩展|延伸|补充)(?=$|[\s:：（(【\[】\]）)])/;

    var OUTER_PAIRS = [
        ["【", "】"],
        ["[", "]"],
        ["（", "）"],
        ["(", ")"],
        ["「", "」"],
        ["『", "』"]
    ];

    var BLOCK_TAGS = {
        P: true, DIV: true, LI: true,
        H1: true, H2: true, H3: true, H4: true, H5: true, H6: true,
        BLOCKQUOTE: true, PRE: true, TR: true, HR: true,
        DT: true, DD: true, TABLE: true, UL: true, OL: true,
        SECTION: true, ARTICLE: true, HEADER: true, FOOTER: true,
        FIGURE: true, FIGCAPTION: true
    };
    var IGNORED_TAGS = {
        SCRIPT: true, STYLE: true, NOSCRIPT: true, TEMPLATE: true
    };

    var CHEVRON_SVG =
        '<svg class="cb-bq-chevron" width="14" height="14" viewBox="0 0 24 24" ' +
        'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
        'stroke-linejoin="round" aria-hidden="true">' +
        '<path d="m6 9 6 6 6-6"/></svg>';

    var enhancedWrappers = [];
    var batchBarEl = null;
    var idCounter = 0;
    var registeredShortcuts = null;
    var shortcutRegistrationQueued = false;

    function isBalancedOuterPair(str, open, close) {
        if (str.length < 2 || str.charAt(0) !== open || str.charAt(str.length - 1) !== close) {
            return false;
        }
        var depth = 0;
        for (var i = 0; i < str.length; i++) {
            var ch = str.charAt(i);
            if (ch === open) {
                depth += 1;
            } else if (ch === close) {
                depth -= 1;
                if (depth === 0 && i < str.length - 1) {
                    return false;
                }
            }
        }
        return depth === 0;
    }

    function normalizeFirstLine(raw) {
        var text = String(raw == null ? "" : raw).replace(/[\u200B-\u200D\uFEFF]/g, "");
        var lines = text.split(/\r?\n/);
        var line = "";
        for (var i = 0; i < lines.length; i++) {
            var trimmed = lines[i].trim();
            if (trimmed) {
                line = trimmed;
                break;
            }
        }
        if (!line) return "";

        line = line.replace(/[\t\u00A0\u3000 ]+/g, " ").trim();

        var prev;
        do {
            prev = line;
            // 先剥离首部空白、引用符、常见装饰符号（含 Emoji）与无序列表项前缀，
            // 保留成对 Markdown 粗体/斜体标记交由下一步完整解包
            line = line
                .replace(/^[\s>#•·►▸▪▫●○◆◇★☆\u2600-\u27BF\uD83C-\uDBFF\uDC00-\uDFFF\uFE0F\u20E3]+/, "")
                .replace(/^(?:[-—–]+|\*\s+)/, "")
                .trim();
            // 剥离行首未渲染的 Markdown 粗体/斜体/下划线标记
            line = line
                .replace(/^\*\*([^*]+)\*\*/, "$1")
                .replace(/^__([^_]+)__/, "$1")
                .replace(/^\*([^*]+)\*/, "$1")
                .trim();
            // 剥离成对外层包围括号（如【答案与解析】、（导读）、[知识补充]）
            for (var p = 0; p < OUTER_PAIRS.length; p++) {
                if (isBalancedOuterPair(line, OUTER_PAIRS[p][0], OUTER_PAIRS[p][1])) {
                    line = line.slice(1, -1).trim();
                }
            }
        } while (line !== prev);

        // 若仍以孤立前导开括号开头（如「【答案与解析】选A」），仅剥离前导开括号，保留闭括号作边界
        line = line.replace(/^[【\[（(「『*]+/, "").trim();
        return line;
    }

    function classifyBlockquote(firstLine, charCount) {
        var normalized = normalizeFirstLine(firstLine);
        if (normalized) {
            if (EXAMPLE_PREFIX_RE.test(normalized)) {
                return { kind: "example", collapsible: true };
            }
            if (ANALYSIS_PREFIX_RE.test(normalized)) {
                return { kind: "analysis", collapsible: true };
            }
            if (INTRO_PREFIX_RE.test(normalized) || INTRO_CONTINUE_RE.test(normalized)) {
                return { kind: "intro", collapsible: false };
            }
            if (SUPPLEMENT_PREFIX_RE.test(normalized)) {
                return { kind: "supplement", collapsible: true };
            }
        }
        var count = typeof charCount === "number" && !isNaN(charCount) ? charCount : 0;
        return {
            kind: "quote",
            collapsible: count >= LONG_QUOTE_CHAR_THRESHOLD
        };
    }

    function isAnswerKind(kind) {
        return kind === "analysis" || kind === "example";
    }

    function buildSummaryTitle(kind, firstLine) {
        // 答案、例题、补充类使用固定安全标题，绝不泄漏首行正文内容
        if (kind === "analysis") return "答案与解析";
        if (kind === "example") return "例题解析";
        if (kind === "supplement") return "知识补充";

        var rawLines = String(firstLine == null ? "" : firstLine)
            .replace(/[\u200B-\u200D\uFEFF]/g, "")
            .split(/\r?\n/);
        var raw = "";
        for (var i = 0; i < rawLines.length; i++) {
            var trimmed = rawLines[i].trim();
            if (trimmed) {
                raw = trimmed;
                break;
            }
        }
        raw = raw.replace(/\s+/g, " ").replace(/[:：]\s*$/, "").trim();
        if (!raw) {
            return "长引用";
        }
        if (raw.length > QUOTE_TITLE_MAX_LEN) {
            return raw.slice(0, QUOTE_TITLE_MAX_LEN - 1) + "…";
        }
        return raw;
    }

    function getActionLabels(kind) {
        if (kind === "analysis") {
            return { expand: "查看答案与解析", collapse: "收起解析" };
        }
        if (kind === "example") {
            return { expand: "查看解题过程", collapse: "收起解析" };
        }
        if (kind === "supplement") {
            return { expand: "查看补充知识", collapse: "收起" };
        }
        return { expand: "展开全文", collapse: "收起" };
    }

    function getHeaderTitleHint(kind) {
        if (kind === "analysis") return "展开或收起答案与解析（快捷键 A）";
        if (kind === "example") return "展开或收起例题解析（快捷键 A）";
        if (kind === "supplement") return "展开或收起知识补充";
        return "展开或收起长引用";
    }

    // 尊重首段块级边界与 <br> 换行提取首个非空逻辑行，避免触发布局回流的 innerText 读取
    function extractFirstLogicalLine(root) {
        var buf = "";
        var found = "";

        function flush() {
            var trimmed = buf.replace(/[\t\u00A0\u3000 ]+/g, " ").trim();
            if (trimmed) {
                found = trimmed;
                return true;
            }
            buf = "";
            return false;
        }

        function walk(node) {
            if (found || !node) return;
            var children = node.childNodes;
            for (var i = 0; i < children.length && !found; i++) {
                var child = children[i];
                if (child.nodeType === 3) {
                    var val = String(child.nodeValue || "").replace(/[\u200B-\u200D\uFEFF]/g, "");
                    if (!val) continue;
                    var parts = val.split(/\r?\n/);
                    for (var p = 0; p < parts.length && !found; p++) {
                        if (parts[p]) {
                            buf += parts[p];
                        }
                        if (p < parts.length - 1) {
                            flush();
                        }
                    }
                } else if (child.nodeType === 1) {
                    var tag = child.tagName ? child.tagName.toUpperCase() : "";
                    if (IGNORED_TAGS[tag]) continue;
                    if (tag === "BR") {
                        flush();
                        continue;
                    }
                    if (BLOCK_TAGS[tag]) {
                        if (flush()) return;
                        walk(child);
                        if (!found) flush();
                    } else {
                        walk(child);
                    }
                }
            }
        }

        walk(root);
        if (!found) flush();
        return found;
    }

    function extractBlockquoteInfo(bq) {
        var text = String(bq.textContent || "").replace(/[\u200B-\u200D\uFEFF]/g, "");
        var compactChars = text.replace(/\s+/g, "").length;
        if (compactChars === 0) {
            return { firstLine: "", charCount: 0 };
        }
        return {
            firstLine: extractFirstLogicalLine(bq),
            charCount: compactChars
        };
    }

    function getAnswerWrappers() {
        var list = [];
        for (var i = 0; i < enhancedWrappers.length; i++) {
            var wrapper = enhancedWrappers[i];
            if (isAnswerKind(wrapper.getAttribute("data-cb-bq-kind"))) {
                list.push(wrapper);
            }
        }
        return list;
    }

    function allocateViewportId() {
        var candidate;
        do {
            idCounter += 1;
            candidate = "cb-bq-viewport-" + idCounter;
        } while (typeof document !== "undefined" && document.getElementById(candidate));
        return candidate;
    }

    function syncBatchBarState() {
        if (!batchBarEl) return;
        var answerWrappers = getAnswerWrappers();
        var total = answerWrappers.length;
        var collapsedCount = 0;
        for (var i = 0; i < total; i++) {
            if (answerWrappers[i].classList.contains("is-collapsed")) {
                collapsedCount += 1;
            }
        }
        var countEl = batchBarEl.querySelector(".cb-bq-batch-count");
        var btnEl = batchBarEl.querySelector(".cb-bq-batch-btn");
        if (countEl) {
            countEl.textContent = "本文含 " + total + " 处答案解析";
        }
        if (btnEl) {
            var allExpanded = collapsedCount === 0;
            btnEl.setAttribute("data-target-action", allExpanded ? "collapse" : "expand");
            btnEl.textContent = allExpanded ? "收起全部解析" : "展开全部解析";
        }
    }

    function setWrapperExpanded(wrapper, expanded, skipBatchSync) {
        if (!wrapper) return;
        var isExpanded = Boolean(expanded);
        wrapper.classList.toggle("is-collapsed", !isExpanded);
        wrapper.classList.toggle("is-expanded", isExpanded);

        var kind = wrapper.getAttribute("data-cb-bq-kind") || "quote";
        var labels = getActionLabels(kind);
        var btn = wrapper.querySelector(".cb-bq-header");
        var viewport = wrapper.querySelector(".cb-bq-viewport");
        if (btn) {
            btn.setAttribute("aria-expanded", isExpanded ? "true" : "false");
            if (viewport && viewport.id) {
                btn.setAttribute("aria-controls", viewport.id);
            }
            var labelSpan = btn.querySelector(".cb-bq-toggle-label");
            if (labelSpan) {
                labelSpan.textContent = isExpanded ? labels.collapse : labels.expand;
            }
        }
        if (!skipBatchSync) {
            syncBatchBarState();
        }
    }

    function isWrapperExpanded(wrapper) {
        if (!wrapper || !wrapper.classList) return false;
        return wrapper.classList.contains("is-expanded") && !wrapper.classList.contains("is-collapsed");
    }

    function dispatchReadyEvent() {
        if (typeof document === "undefined" || typeof document.dispatchEvent !== "function") return;
        var evt = null;
        if (typeof CustomEvent === "function") {
            evt = new CustomEvent("myblog:blockquotes-ready");
        } else if (typeof window !== "undefined" && typeof window.CustomEvent === "function") {
            evt = new window.CustomEvent("myblog:blockquotes-ready");
        } else if (typeof document.createEvent === "function") {
            evt = document.createEvent("CustomEvent");
            evt.initCustomEvent("myblog:blockquotes-ready", false, false, null);
        }
        if (evt) {
            document.dispatchEvent(evt);
        }
    }

    function toggleAllAnswers() {
        var answerWrappers = getAnswerWrappers();
        if (answerWrappers.length === 0) {
            return { changed: false, expanded: false, count: 0 };
        }
        var remaining = 0;
        for (var i = 0; i < answerWrappers.length; i++) {
            if (answerWrappers[i].classList.contains("is-collapsed")) {
                remaining += 1;
            }
        }
        var expandAll = remaining > 0;
        if (expandAll) {
            var confirmed = typeof window !== "undefined" && typeof window.confirm === "function"
                ? window.confirm("将显示剩余 " + remaining + " 处解析，可能提前看到答案。确定展开吗？")
                : true;
            if (!confirmed) {
                return { changed: false, expanded: true, count: answerWrappers.length, cancelled: true };
            }
        }
        for (var j = 0; j < answerWrappers.length; j++) {
            setWrapperExpanded(answerWrappers[j], expandAll, true);
        }
        syncBatchBarState();
        return { changed: true, expanded: expandAll, count: answerWrappers.length };
    }

    function ensureBatchBar() {
        var answerWrappers = getAnswerWrappers();
        if (answerWrappers.length < 2) return;

        if (!batchBarEl) {
            var existingBar = document.querySelector("[data-cb-bq-batch-bar]");
            if (existingBar) {
                batchBarEl = existingBar;
            }
        }
        if (!batchBarEl) {
            var firstAnswer = answerWrappers[0];
            if (!firstAnswer || !firstAnswer.parentNode) return;

            var bar = document.createElement("div");
            bar.className = "cb-bq-batch-bar";
            bar.setAttribute("data-cb-bq-batch-bar", "1");

            var countSpan = document.createElement("span");
            countSpan.className = "cb-bq-batch-count";

            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "cb-bq-batch-btn";
            btn.setAttribute("title", "展开或收起本页全部答案解析（快捷键 Shift+A）");
            btn.setAttribute("aria-keyshortcuts", "Shift+A");
            btn.addEventListener("click", function () {
                toggleAllAnswers();
            });

            bar.appendChild(countSpan);
            bar.appendChild(btn);
            firstAnswer.parentNode.insertBefore(bar, firstAnswer);
            batchBarEl = bar;
        }
        syncBatchBarState();
    }

    function shouldSkipBlockquote(bq) {
        if (!bq || bq.getAttribute("data-bq-enhanced") === "1") return true;
        if (bq.getAttribute("data-no-collapse") === "1") return true;
        // 仅跳过嵌套在父级 blockquote 内的引用；外层引用本身正常参与分类
        if (bq.parentElement && bq.parentElement.closest("blockquote")) return true;
        if (bq.closest("details")) return true;
        if (bq.closest(".cb-bq-collapsible")) return true;
        if (bq.closest(".detail-author-card")) return true;
        return false;
    }

    function wrapBlockquote(item) {
        var bq = item.bq;
        var kind = item.kind;
        var info = item.info;
        if (!bq || !bq.parentNode || bq.getAttribute("data-bq-enhanced") === "1") return;

        bq.setAttribute("data-bq-enhanced", "1");
        var viewportId = allocateViewportId();

        var wrapper = document.createElement("div");
        wrapper.className = "cb-bq-collapsible is-collapsed";
        wrapper.setAttribute("data-cb-bq-collapsible", "1");
        wrapper.setAttribute("data-cb-bq-kind", kind);

        var viewport = document.createElement("div");
        viewport.className = "cb-bq-viewport";
        viewport.id = viewportId;

        var headerBtn = document.createElement("button");
        headerBtn.type = "button";
        headerBtn.className = "cb-bq-header";
        headerBtn.setAttribute("title", getHeaderTitleHint(kind));
        if (isAnswerKind(kind)) {
            headerBtn.setAttribute("aria-keyshortcuts", "a");
        }
        headerBtn.setAttribute("aria-expanded", "false");
        headerBtn.setAttribute("aria-controls", viewportId);

        var titleSpan = document.createElement("span");
        titleSpan.className = "cb-bq-title";
        titleSpan.textContent = buildSummaryTitle(kind, info.firstLine);

        var rightGroup = document.createElement("span");
        rightGroup.className = "cb-bq-header-right";

        var meta = document.createElement("span");
        meta.className = "cb-bq-meta";
        meta.textContent = info.charCount > 0 ? ("约 " + info.charCount + " 字") : "";

        var togglePill = document.createElement("span");
        togglePill.className = "cb-bq-toggle-pill";
        togglePill.innerHTML = '<span class="cb-bq-toggle-label"></span>' + CHEVRON_SVG;

        if (meta.textContent) {
            rightGroup.appendChild(meta);
        }
        rightGroup.appendChild(togglePill);

        headerBtn.appendChild(titleSpan);
        headerBtn.appendChild(rightGroup);

        headerBtn.addEventListener("click", function () {
            var willExpand = wrapper.classList.contains("is-collapsed");
            setWrapperExpanded(wrapper, willExpand);
        });

        var parent = bq.parentNode;
        parent.insertBefore(wrapper, bq);
        viewport.appendChild(bq);
        wrapper.appendChild(headerBtn);
        wrapper.appendChild(viewport);

        setWrapperExpanded(wrapper, false, true);
        enhancedWrappers.push(wrapper);
    }

    function expandForHashTarget() {
        var hash = window.location.hash;
        if (!hash || hash.length < 2) return;
        var targetId = "";
        try {
            targetId = decodeURIComponent(hash.slice(1));
        } catch (_err) {
            targetId = hash.slice(1);
        }
        var target = targetId ? document.getElementById(targetId) : null;
        if (!target) return;
        var collapsible = target.closest(".cb-bq-collapsible.is-collapsed");
        if (collapsible) {
            setWrapperExpanded(collapsible, true);
        }
    }

    function findNearestVisibleAnswerWrapper() {
        var answerWrappers = getAnswerWrappers();
        var header = document.querySelector(".site-header");
        var topSafe = header ? header.getBoundingClientRect().height + 12 : 76;
        var readingLine = window.innerHeight * 0.35;
        var nearest = null;
        var nearestDistance = Infinity;
        answerWrappers.forEach(function (wrapper) {
            var rect = wrapper.getBoundingClientRect();
            if (rect.bottom <= topSafe || rect.top >= window.innerHeight - 12 || rect.height <= 0) return;
            // 阅读线正落在某道已展开的长解析块内时优先命中该块，避免误掀开下一题剧透答案
            var distance;
            if (rect.top <= readingLine && rect.bottom >= readingLine) {
                distance = 0;
            } else if (readingLine < rect.top) {
                distance = rect.top - readingLine;
            } else {
                distance = readingLine - rect.bottom;
            }
            if (distance < nearestDistance) {
                nearest = wrapper;
                nearestDistance = distance;
            }
        });
        return nearest;
    }

    function pulseWrapper(wrapper) {
        window.clearTimeout(wrapper._shortcutPulseTimer);
        wrapper.classList.remove("is-shortcut-pulse");
        // 触发布局，让连续按键也能重新播放光晕。
        void wrapper.offsetWidth;
        wrapper.classList.add("is-shortcut-pulse");
        wrapper._shortcutPulseTimer = window.setTimeout(function () {
            wrapper.classList.remove("is-shortcut-pulse");
        }, 680);
    }

    function registerStudyShortcuts() {
        var shortcuts = window.__myblogShortcuts;
        if (!shortcuts) {
            if (!shortcutRegistrationQueued) {
                shortcutRegistrationQueued = true;
                (window.__myblogShortcutsQueue = window.__myblogShortcutsQueue || []).push(function () {
                    shortcutRegistrationQueued = false;
                    registerStudyShortcuts();
                });
            }
            return;
        }
        var answerCount = getAnswerWrappers().length;
        shortcuts.setPageContext({ detailStats: { collapsibleCount: answerCount } });
        if (registeredShortcuts === shortcuts) return;
        shortcuts.register({
            id: "study-toggle-nearest-answer",
            keys: ["a"], displayKeys: ["A"], scope: "study", group: "study", order: 10,
            label: "展开 / 收起当前题答案与解析",
            description: "切换视口内最靠近阅读线的答案解析",
            when: function () { return getAnswerWrappers().length > 0; },
            handler: function () {
                var answerWrappers = getAnswerWrappers();
                var nearest = findNearestVisibleAnswerWrapper();
                if (!nearest) {
                    shortcuts.notify("当前视口暂无可折叠答案 · 按 Shift+A 可控制整页");
                    return;
                }
                var willExpand = nearest.classList.contains("is-collapsed");
                var title = nearest.querySelector(".cb-bq-title");
                var titleText = title ? title.textContent : "答案与解析";
                var idx = answerWrappers.indexOf(nearest);
                setWrapperExpanded(nearest, willExpand);
                pulseWrapper(nearest);
                shortcuts.notify((willExpand ? "已展开：" : "已收起：") + titleText + "（第 " + (idx + 1) + "/" + answerWrappers.length + " 处）");
            }
        });
        shortcuts.register({
            id: "study-toggle-all-answers",
            keys: ["Shift+A"], displayKeys: ["Shift", "A"], scope: "study", group: "study", order: 20,
            label: "展开 / 收起本页全部答案解析",
            description: "统一切换本页答案解析（展开全部前二次确认）",
            when: function () { return getAnswerWrappers().length > 0; },
            handler: function () {
                var result = toggleAllAnswers();
                if (!result.changed) return;
                shortcuts.notify((result.expanded ? "已展开全部 " : "已收起全部 ") + result.count + " 处解析");
            }
        });
        registeredShortcuts = shortcuts;
    }

    function scanAndEnhance() {
        // 读阶段：先批量扫描并分类所有候选引用，不修改 DOM
        var nodes = document.querySelectorAll(BLOCKQUOTE_SELECTOR);
        var toWrap = [];
        for (var i = 0; i < nodes.length; i++) {
            var bq = nodes[i];
            if (shouldSkipBlockquote(bq)) continue;
            var info = extractBlockquoteInfo(bq);
            var classification = classifyBlockquote(info.firstLine, info.charCount);
            if (classification.collapsible) {
                toWrap.push({
                    bq: bq,
                    kind: classification.kind,
                    info: info
                });
            }
        }
        // 写阶段：仅批量包裹需要折叠的引用，未折叠的引用保持原始 <blockquote> 原样不动
        for (var j = 0; j < toWrap.length; j++) {
            wrapBlockquote(toWrap[j]);
        }
        ensureBatchBar();
        expandForHashTarget();
        registerStudyShortcuts();
        dispatchReadyEvent();
    }

    if (typeof window !== "undefined") {
        window.MyBlogBlockquotes = {
            getAnswers: getAnswerWrappers,
            setExpanded: setWrapperExpanded,
            isExpanded: isWrapperExpanded
        };
    }

    if (typeof window !== "undefined" && typeof document !== "undefined") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", scanAndEnhance);
        } else {
            scanAndEnhance();
        }
        // load 后幂等复检，确保动态注入内容也能被识别且不重复包裹或重复插入汇总栏
        window.addEventListener("load", scanAndEnhance);
        window.addEventListener("hashchange", expandForHashTarget);
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = {
            LONG_QUOTE_CHAR_THRESHOLD: LONG_QUOTE_CHAR_THRESHOLD,
            normalizeFirstLine: normalizeFirstLine,
            classifyBlockquote: classifyBlockquote,
            isAnswerKind: isAnswerKind,
            buildSummaryTitle: buildSummaryTitle,
            getActionLabels: getActionLabels,
            isWrapperExpanded: isWrapperExpanded
        };
    }
})();
