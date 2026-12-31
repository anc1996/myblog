/**
 * 详情页右栏「本文统计」正文划选实时字数统计模块 (detail-word-count.js)
 * 1. 与后端 word-count-v1 使用完全一致的词元正则（单汉字=1，连续英文/数字/下划线词=1，标点空白=0）；
 * 2. 仅统计与 #article-start 相交的选区，跳过代码体/Mermaid/表格工具栏/按钮/aria-hidden 等非正文子树，
 *    最外层公式容器相交计 1 且不重复计入内部文本，普通行内 <code> 与折叠 <details> 正常计入；
 * 3. 零副作用：不写 localStorage、不发请求、不自动展开右栏或 Popover、不抢焦点；
 * 4. 兼容浏览器 IIFE 与 Node CommonJS 导出，供单测直接验证纯函数与交互逻辑。
 */
(function (root) {
    "use strict";

    var WORD_UNIT_RE = /[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]|[A-Za-z0-9_]+/g;
    var DEFAULT_HINT_TEXT = "划选正文可查看选中字数";
    var SELECTION_THROTTLE_MS = 100;
    var LIVE_REGION_DEBOUNCE_MS = 250;

    var EXCLUDED_TAGS = new Set([
        "PRE",
        "SCRIPT",
        "STYLE",
        "SVG",
        "NOSCRIPT",
        "TEMPLATE",
        "BUTTON",
        "SELECT",
        "OPTION",
        "TEXTAREA"
    ]);

    var EXCLUDED_CLASSES = new Set([
        "cb-mermaid-header",
        "cb-mermaid-source-wrapper",
        "cb-mermaid-status",
        "cb-mermaid-viewport",
        "cb-table-toolbar",
        "cb-table-source-pane",
        "cb-table-copy-btn",
        "cb-table-split-btn",
        "code-header",
        "code-body",
        "step-code-container",
        "cb-cell-code",
        "katex-mathml"
    ]);

    var MATH_CLASSES = new Set([
        "cb-math",
        "cb-math-inline",
        "cb-math-display",
        "cb-math-block"
    ]);

    // 跨块级元素与显式换行边界追加空格，避免上一段尾词与下一段首词粘连成一个英文词。
    var BLOCK_BOUNDARY_TAGS = new Set([
        "ADDRESS",
        "ARTICLE",
        "ASIDE",
        "BLOCKQUOTE",
        "BR",
        "CAPTION",
        "DD",
        "DETAILS",
        "DIALOG",
        "DIV",
        "DL",
        "DT",
        "FIELDSET",
        "FIGCAPTION",
        "FIGURE",
        "FOOTER",
        "FORM",
        "H1",
        "H2",
        "H3",
        "H4",
        "H5",
        "H6",
        "HEADER",
        "HGROUP",
        "HR",
        "LI",
        "MAIN",
        "NAV",
        "OL",
        "P",
        "SECTION",
        "SUMMARY",
        "TABLE",
        "TBODY",
        "TD",
        "TFOOT",
        "TH",
        "THEAD",
        "TR",
        "UL"
    ]);

    function countUnits(text) {
        if (typeof text !== "string" || !text) return 0;
        var matches = text.match(WORD_UNIT_RE);
        return matches ? matches.length : 0;
    }

    function formatNumber(n) {
        if (typeof n !== "number" || !Number.isFinite(n) || n <= 0) return "0";
        return String(Math.floor(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    }

    function formatPercent(selectedUnits, totalUnits) {
        if (
            typeof selectedUnits !== "number" ||
            !Number.isFinite(selectedUnits) ||
            selectedUnits <= 0 ||
            typeof totalUnits !== "number" ||
            !Number.isFinite(totalUnits) ||
            totalUnits <= 0
        ) {
            return "";
        }
        var pct = Math.min(100, (selectedUnits / totalUnits) * 100);
        return pct.toFixed(1) + "%";
    }

    function getTagName(node) {
        if (!node || typeof node.tagName !== "string") return "";
        return node.tagName.toUpperCase();
    }

    function getElementClasses(el) {
        if (!el) return [];
        if (el.classList && typeof el.classList.length === "number") {
            var list = [];
            for (var i = 0; i < el.classList.length; i += 1) {
                if (el.classList[i]) list.push(el.classList[i]);
            }
            return list;
        }
        var raw = "";
        if (typeof el.className === "string") {
            raw = el.className;
        } else if (typeof el.getAttribute === "function") {
            raw = el.getAttribute("class") || "";
        }
        if (!raw) return [];
        return raw.trim().split(/\s+/).filter(Boolean);
    }

    function hasAnyClass(el, classSet) {
        var classes = getElementClasses(el);
        for (var i = 0; i < classes.length; i += 1) {
            if (classSet.has(classes[i])) return true;
        }
        return false;
    }

    function isAriaHidden(el) {
        if (!el || typeof el.getAttribute !== "function") return false;
        var val = el.getAttribute("aria-hidden");
        if (val === null || val === undefined) return false;
        return String(val).trim().toLowerCase() === "true";
    }

    function isExcludedElement(el) {
        if (!el || el.nodeType !== 1) return false;
        var tag = getTagName(el);
        if (EXCLUDED_TAGS.has(tag)) return true;
        if (isAriaHidden(el)) return true;
        if (hasAnyClass(el, EXCLUDED_CLASSES)) return true;
        return false;
    }

    function isMathElement(el) {
        if (!el || el.nodeType !== 1) return false;
        return hasAnyClass(el, MATH_CLASSES);
    }

    function isBlockBoundaryElement(el) {
        if (!el || el.nodeType !== 1) return false;
        return BLOCK_BOUNDARY_TAGS.has(getTagName(el));
    }

    function nodeContains(ancestor, target) {
        if (!ancestor || !target) return false;
        if (typeof ancestor.contains === "function") {
            try {
                return Boolean(ancestor.contains(target));
            } catch (_err) {
                // fallback to parent walk
            }
        }
        var cur = target;
        while (cur) {
            if (cur === ancestor) return true;
            cur = cur.parentNode;
        }
        return false;
    }

    function getNodeMaxOffset(node) {
        if (!node) return 0;
        if (node.nodeType === 3) {
            return typeof node.nodeValue === "string" ? node.nodeValue.length : 0;
        }
        return node.childNodes ? node.childNodes.length : 0;
    }

    function isBoundaryAtNodeStart(node, container, offset) {
        if (!node || !container) return false;
        if (container === node) return offset <= 0;
        if (!nodeContains(node, container)) return false;
        if (offset > 0) return false;
        var cur = container;
        while (cur && cur !== node) {
            var parent = cur.parentNode;
            if (!parent || parent.firstChild !== cur) return false;
            cur = parent;
        }
        return cur === node;
    }

    function isBoundaryAtNodeEnd(node, container, offset) {
        if (!node || !container) return false;
        if (container === node) return offset >= getNodeMaxOffset(node);
        if (!nodeContains(node, container)) return false;
        if (offset < getNodeMaxOffset(container)) return false;
        var cur = container;
        while (cur && cur !== node) {
            var parent = cur.parentNode;
            if (!parent || parent.lastChild !== cur) return false;
            cur = parent;
        }
        return cur === node;
    }

    function rangeIntersectsNode(range, node) {
        if (!range || !node) return false;
        if (typeof range.intersectsNode === "function") {
            try {
                return Boolean(range.intersectsNode(node));
            } catch (_err) {
                return false;
            }
        }
        return false;
    }

    function rangeIntersectsMathElement(range, mathEl) {
        if (!rangeIntersectsNode(range, mathEl)) return false;
        // 排除选区恰好止于公式最前端或始于公式最末尾（实际零内容重叠）的边界误判。
        if (isBoundaryAtNodeStart(mathEl, range.endContainer, range.endOffset)) return false;
        if (isBoundaryAtNodeEnd(mathEl, range.startContainer, range.startOffset)) return false;
        return true;
    }

    function sliceTextNodeForRange(textNode, range) {
        var raw = textNode && typeof textNode.nodeValue === "string" ? textNode.nodeValue : "";
        if (!raw) return "";
        var start = range.startContainer === textNode ? range.startOffset : 0;
        var end = range.endContainer === textNode ? range.endOffset : raw.length;
        if (start < 0) start = 0;
        if (end > raw.length) end = raw.length;
        if (end <= start) return "";
        return raw.slice(start, end);
    }

    function collectRangeContent(range, articleRoot, parts, countedMathNodes) {
        if (!range || range.collapsed || !articleRoot) return 0;
        if (!rangeIntersectsNode(range, articleRoot)) return 0;

        var mathAdded = 0;

        function pushSeparator() {
            if (parts.length > 0 && parts[parts.length - 1] !== " ") {
                parts.push(" ");
            }
        }

        function walk(node, isRoot) {
            if (!node) return;

            if (node.nodeType === 3) {
                if (!rangeIntersectsNode(range, node)) return;
                var slice = sliceTextNodeForRange(node, range);
                if (slice) {
                    parts.push(slice);
                }
                return;
            }

            if (node.nodeType !== 1) return;

            if (!isRoot) {
                if (!rangeIntersectsNode(range, node)) {
                    return;
                }
                if (isExcludedElement(node)) {
                    pushSeparator();
                    return;
                }
                if (isMathElement(node)) {
                    if (rangeIntersectsMathElement(range, node)) {
                        if (!countedMathNodes.has(node)) {
                            countedMathNodes.add(node);
                            mathAdded += 1;
                        }
                        pushSeparator();
                    }
                    return;
                }
            }

            var blockBoundary = !isRoot && isBlockBoundaryElement(node);
            if (blockBoundary) pushSeparator();

            var children = node.childNodes;
            if (children && children.length) {
                for (var i = 0; i < children.length; i += 1) {
                    walk(children[i], false);
                }
            }

            if (blockBoundary) pushSeparator();
        }

        walk(articleRoot, true);
        return mathAdded;
    }

    function countRangeUnits(range, articleRoot) {
        if (!range || range.collapsed || !articleRoot) return 0;
        var parts = [];
        var countedMathNodes = new Set();
        var mathCount = collectRangeContent(range, articleRoot, parts, countedMathNodes);
        return countUnits(parts.join("")) + mathCount;
    }

    function countSelectionUnits(selection, articleRoot) {
        if (!selection || !articleRoot) return 0;
        var rangeCount = typeof selection.rangeCount === "number" ? selection.rangeCount : 0;
        if (rangeCount <= 0 || selection.isCollapsed) return 0;

        var parts = [];
        var countedMathNodes = new Set();
        var mathCount = 0;

        for (var i = 0; i < rangeCount; i += 1) {
            var range = typeof selection.getRangeAt === "function" ? selection.getRangeAt(i) : null;
            if (!range || range.collapsed) continue;
            if (parts.length > 0 && parts[parts.length - 1] !== " ") {
                parts.push(" ");
            }
            mathCount += collectRangeContent(range, articleRoot, parts, countedMathNodes);
        }

        return countUnits(parts.join("")) + mathCount;
    }

    function renderSelectionState(selectionEl, selectedUnits, totalUnits, doc) {
        if (!selectionEl) return;
        var ownerDoc = doc || selectionEl.ownerDocument || (typeof document !== "undefined" ? document : null);
        while (selectionEl.firstChild) {
            selectionEl.removeChild(selectionEl.firstChild);
        }

        if (typeof selectedUnits !== "number" || !Number.isFinite(selectedUnits) || selectedUnits <= 0) {
            if (selectionEl.classList) {
                selectionEl.classList.remove("is-active");
            }
            selectionEl.textContent = DEFAULT_HINT_TEXT;
            return;
        }

        if (selectionEl.classList) {
            selectionEl.classList.add("is-active");
        }

        if (!ownerDoc) {
            var fallbackPct = formatPercent(selectedUnits, totalUnits);
            selectionEl.textContent = fallbackPct
                ? "选中 " + formatNumber(selectedUnits) + " 字 · 占全文 " + fallbackPct
                : "选中 " + formatNumber(selectedUnits) + " 字";
            return;
        }

        selectionEl.appendChild(ownerDoc.createTextNode("选中 "));

        var countEl = ownerDoc.createElement("strong");
        countEl.className = "detail-stats-num";
        countEl.textContent = formatNumber(selectedUnits);
        selectionEl.appendChild(countEl);

        var pctText = formatPercent(selectedUnits, totalUnits);
        if (pctText) {
            selectionEl.appendChild(ownerDoc.createTextNode(" 字 · 占全文 "));
            var pctEl = ownerDoc.createElement("span");
            pctEl.className = "detail-stats-num";
            pctEl.textContent = pctText;
            selectionEl.appendChild(pctEl);
        } else {
            selectionEl.appendChild(ownerDoc.createTextNode(" 字"));
        }
    }

    function formatLiveAnnouncement(selectedUnits, totalUnits) {
        if (typeof selectedUnits !== "number" || !Number.isFinite(selectedUnits) || selectedUnits <= 0) {
            return "";
        }
        var pctText = formatPercent(selectedUnits, totalUnits);
        if (pctText) {
            return "已选中正文 " + formatNumber(selectedUnits) + " 字，占全文 " + pctText;
        }
        return "已选中正文 " + formatNumber(selectedUnits) + " 字";
    }

    function parseTotalUnits(cardEl) {
        if (!cardEl || typeof cardEl.getAttribute !== "function") return 0;
        var raw = cardEl.getAttribute("data-total-units");
        if (raw === null || raw === undefined || raw === "") return 0;
        var n = Number(raw);
        if (!Number.isFinite(n) || n <= 0) return 0;
        return Math.floor(n);
    }

    function initDetailWordCount(options) {
        var opts = options || {};
        var doc = opts.doc || (typeof document !== "undefined" ? document : null);
        var win = opts.win || (typeof window !== "undefined" ? window : null);
        if (!doc) return null;

        var cardEl = doc.querySelector("[data-word-count-card]");
        var selectionEl = cardEl ? cardEl.querySelector("[data-word-count-selection]") : null;
        var articleRoot = doc.getElementById("article-start");
        if (!cardEl || !selectionEl || !articleRoot) return null;

        var liveRegion = doc.querySelector("[data-detail-live-region]");
        var totalUnits = parseTotalUnits(cardEl);
        var throttleMs = typeof opts.throttleMs === "number" ? opts.throttleMs : SELECTION_THROTTLE_MS;
        var announceDebounceMs = typeof opts.announceDebounceMs === "number"
            ? opts.announceDebounceMs
            : LIVE_REGION_DEBOUNCE_MS;

        var lastRenderedUnits = 0;
        var lastAnnouncedUnits = 0;
        var lastRunAt = 0;
        var throttleTimer = null;
        var rafId = null;
        var announceTimer = null;
        var destroyed = false;

        var getSelectionFn = function () {
            if (typeof opts.getSelection === "function") return opts.getSelection();
            if (win && typeof win.getSelection === "function") return win.getSelection();
            if (typeof doc.getSelection === "function") return doc.getSelection();
            return null;
        };

        function scheduleAnnouncement(nextUnits) {
            if (!liveRegion) return;
            if (announceTimer !== null) {
                clearTimeout(announceTimer);
                announceTimer = null;
            }
            announceTimer = setTimeout(function () {
                announceTimer = null;
                if (destroyed) return;
                if (nextUnits === lastAnnouncedUnits) return;
                lastAnnouncedUnits = nextUnits;
                liveRegion.textContent = formatLiveAnnouncement(nextUnits, totalUnits);
            }, announceDebounceMs);
        }

        function updateNow() {
            if (destroyed) return 0;
            lastRunAt = Date.now();
            var selection = getSelectionFn();
            var nextUnits = countSelectionUnits(selection, articleRoot);
            if (nextUnits !== lastRenderedUnits) {
                lastRenderedUnits = nextUnits;
                renderSelectionState(selectionEl, nextUnits, totalUnits, doc);
            }
            scheduleAnnouncement(nextUnits);
            return nextUnits;
        }

        function triggerUpdate() {
            if (destroyed) return;
            if (win && typeof win.requestAnimationFrame === "function") {
                if (rafId !== null) return;
                rafId = win.requestAnimationFrame(function () {
                    rafId = null;
                    updateNow();
                });
                return;
            }
            updateNow();
        }

        function onSelectionChange() {
            if (destroyed) return;
            var elapsed = Date.now() - lastRunAt;
            if (throttleMs <= 0 || elapsed >= throttleMs) {
                if (throttleTimer !== null) {
                    clearTimeout(throttleTimer);
                    throttleTimer = null;
                }
                triggerUpdate();
                return;
            }
            if (throttleTimer === null) {
                throttleTimer = setTimeout(function () {
                    throttleTimer = null;
                    triggerUpdate();
                }, Math.max(0, throttleMs - elapsed));
            }
        }

        doc.addEventListener("selectionchange", onSelectionChange);

        function destroy() {
            if (destroyed) return;
            destroyed = true;
            doc.removeEventListener("selectionchange", onSelectionChange);
            if (throttleTimer !== null) {
                clearTimeout(throttleTimer);
                throttleTimer = null;
            }
            if (rafId !== null && win && typeof win.cancelAnimationFrame === "function") {
                win.cancelAnimationFrame(rafId);
                rafId = null;
            }
            if (announceTimer !== null) {
                clearTimeout(announceTimer);
                announceTimer = null;
            }
        }

        return {
            updateNow: updateNow,
            destroy: destroy
        };
    }

    var api = {
        WORD_UNIT_RE: WORD_UNIT_RE,
        DEFAULT_HINT_TEXT: DEFAULT_HINT_TEXT,
        EXCLUDED_TAGS: EXCLUDED_TAGS,
        EXCLUDED_CLASSES: EXCLUDED_CLASSES,
        MATH_CLASSES: MATH_CLASSES,
        BLOCK_BOUNDARY_TAGS: BLOCK_BOUNDARY_TAGS,
        countUnits: countUnits,
        formatNumber: formatNumber,
        formatPercent: formatPercent,
        formatLiveAnnouncement: formatLiveAnnouncement,
        isExcludedElement: isExcludedElement,
        isMathElement: isMathElement,
        isBlockBoundaryElement: isBlockBoundaryElement,
        countRangeUnits: countRangeUnits,
        countSelectionUnits: countSelectionUnits,
        renderSelectionState: renderSelectionState,
        initDetailWordCount: initDetailWordCount
    };

    if (typeof window !== "undefined") {
        window.MyBlogDetailWordCount = api;
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", function () {
                initDetailWordCount();
            });
        } else {
            initDetailWordCount();
        }
    }
})(typeof window !== "undefined" ? window : globalThis);
