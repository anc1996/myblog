/**
 * 详情页轻量学习模式控制器 (detail-study.js)
 * 1. 仅扫描 [data-detail-shell] #article-start [data-cb-block="markdown"] .cb-markdown-body；
 * 2. 严格识别规范 **习题** N / **例题** N 与阅读材料小题（**阅读材料** + **（1）**），
 *    并与通过 window.MyBlogBlockquotes 暴露的规范答案折叠块一一配对，
 *    显式排除技术文章中的「思路 / 推导 / 证明」与无题干孤立引用，确保 0 误判；
 * 3. 生成稳定题目标识 q1:<block_key>:<question_ordinal>:<subquestion_ordinal>（优先 data-cb-block-id）；
 * 4. 进入学习模式前快照每道答案展开状态并收起未由 URL hash 指定的答案，退出时 100% 还原并保留已存复习标记；
 * 5. 支持 auto/manual 站点默认策略（auto 仅首次初始化触发一次）、#review=<key> 定位题干不展开答案、
 *    复用 window.MyBlogReadingStore 持久化复习标记、版本隔离与跨标签页同步；
 * 6. UX-20 篇内连续复习：学习模式下按正文顺序派生当前正式版本的唯一待复习队列，支持上一题 / 当前题号定位 /
 *    下一题 / 完成本题复习 / 单步撤销 / 全部完成收尾态，切题与撤销均强制折叠答案防剧透且不改 URL hash。
 */
(function (root) {
    "use strict";

    var MARKDOWN_BODY_SELECTOR = '[data-cb-block="markdown"] .cb-markdown-body';
    var HEADING_TAGS = { H1: true, H2: true, H3: true, H4: true, H5: true, H6: true, HR: true };
    var BLOCK_TAGS = {
        P: true, DIV: true, LI: true,
        H1: true, H2: true, H3: true, H4: true, H5: true, H6: true,
        BLOCKQUOTE: true, PRE: true, TR: true, HR: true,
        DT: true, DD: true, TABLE: true, UL: true, OL: true,
        SECTION: true, ARTICLE: true, HEADER: true, FOOTER: true,
        FIGURE: true, FIGCAPTION: true
    };
    var IGNORED_TAGS = { SCRIPT: true, STYLE: true, NOSCRIPT: true, TEMPLATE: true };
    var OUTER_PAIRS = [
        ["【", "】"],
        ["[", "]"],
        ["（", "）"],
        ["(", ")"],
        ["「", "」"],
        ["『", "』"]
    ];

    // 仅承认规范练习题/例题答案解析标题；明确排除技术文常用的「思路 / 推导 / 证明」
    var STRICT_ANSWER_HEADING_RE = /^(?:答案与解析|答案及解析|参考答案|正确答案|答案解析|答案|解析|解答|例题解析|例题解答|解题过程|解题思路)(?=$|[\s:：（(【\[】\]）)])/;
    var QUESTION_FULL_RE = /^(习题|例题)\s*(\d+)(?=$|[\s:：、.．)）])/;
    var QUESTION_LABEL_ONLY_RE = /^(习题|例题)$/;
    var MATERIAL_LABEL_RE = /^阅读材料(?:\s*(?:\d+|[一二三四五六七八九十]+|[（(][一二三四五六七八九十\d]+[）)]))?[：:、.．]?$/;
    var SUBQUESTION_LABEL_RE = /^[（(]\s*(\d+)\s*[）)]/;
    var STRICT_POS_INT_RE = /^[1-9]\d*$/;
    var SVG_NS = "http://www.w3.org/2000/svg";

    var fallbackReadingStore = null;
    if (typeof module !== "undefined" && module.exports && typeof require === "function") {
        try {
            fallbackReadingStore = require("./reading-store.js");
        } catch (_err) {
            fallbackReadingStore = null;
        }
    }

    /**
     * 统一复用 reading-store.js 的白名单题号校验，避免多处复制正则；
     * 若存储模块未加载则 fail-closed 返回空串，确保绝不放行任意文本。
     */
    function normalizeReviewLabel(raw, store) {
        var candidateStore = store || (root && root.MyBlogReadingStore) || fallbackReadingStore;
        if (candidateStore && typeof candidateStore.normalizeReviewLabel === "function") {
            return candidateStore.normalizeReviewLabel(raw);
        }
        return "";
    }

    function createStarIconNode(doc, shellEl) {
        if (shellEl && typeof shellEl.querySelector === "function") {
            var tpl = shellEl.querySelector("template[data-study-review-icon-template]");
            if (tpl && tpl.content && typeof tpl.content.cloneNode === "function") {
                return tpl.content.cloneNode(true);
            }
        }
        if (doc && typeof doc.createElementNS === "function") {
            var svg = doc.createElementNS(SVG_NS, "svg");
            svg.setAttribute("width", "15");
            svg.setAttribute("height", "15");
            svg.setAttribute("viewBox", "0 0 24 24");
            svg.setAttribute("fill", "none");
            svg.setAttribute("stroke", "currentColor");
            svg.setAttribute("stroke-width", "1.75");
            svg.setAttribute("stroke-linecap", "round");
            svg.setAttribute("stroke-linejoin", "round");
            svg.setAttribute("aria-hidden", "true");
            svg.setAttribute("class", "ui-icon");
            var poly = doc.createElementNS(SVG_NS, "polygon");
            poly.setAttribute("points", "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2");
            svg.appendChild(poly);
            return svg;
        }
        return null;
    }

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n <= 0) return null;
        return n;
    }

    function parseNonNegativeInt(raw, fallback) {
        if (raw === null || raw === undefined || raw === "") {
            return fallback !== undefined ? fallback : 0;
        }
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n < 0) return fallback !== undefined ? fallback : 0;
        return n;
    }

    function normalizeSpaces(text) {
        return String(text == null ? "" : text)
            .replace(/[\u200B-\u200D\uFEFF]/g, "")
            .replace(/[\t\u00A0\u3000\r\n ]+/g, " ")
            .trim();
    }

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

    function normalizeFirstHeadingLine(raw) {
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
            line = line
                .replace(/^[\s>#•·►▸▪▫●○◆◇★☆\u2600-\u27BF\uD83C-\uDBFF\uDC00-\uDFFF\uFE0F\u20E3]+/, "")
                .replace(/^(?:[-—–]+|\*\s+)/, "")
                .trim();
            line = line
                .replace(/^\*\*([^*]+)\*\*/, "$1")
                .replace(/^__([^_]+)__/, "$1")
                .replace(/^\*([^*]+)\*/, "$1")
                .trim();
            for (var p = 0; p < OUTER_PAIRS.length; p++) {
                if (isBalancedOuterPair(line, OUTER_PAIRS[p][0], OUTER_PAIRS[p][1])) {
                    line = line.slice(1, -1).trim();
                }
            }
        } while (line !== prev);

        line = line.replace(/^[【\[（(「『*]+/, "").trim();
        return line;
    }

    function extractFirstLogicalLine(nodeRoot) {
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
            var children = node.childNodes || [];
            for (var i = 0; i < children.length && !found; i++) {
                var child = children[i];
                if (child.nodeType === 3) {
                    var val = String(child.nodeValue || "").replace(/[\u200B-\u200D\uFEFF]/g, "");
                    if (!val) continue;
                    var parts = val.split(/\r?\n/);
                    for (var p = 0; p < parts.length && !found; p++) {
                        if (parts[p]) buf += parts[p];
                        if (p < parts.length - 1) flush();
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

        walk(nodeRoot);
        if (!found) flush();
        return found;
    }

    function getFirstMeaningfulChild(el) {
        var children = el && el.childNodes ? el.childNodes : [];
        for (var i = 0; i < children.length; i++) {
            var child = children[i];
            if (child.nodeType === 3) {
                if (normalizeSpaces(child.nodeValue)) {
                    return child;
                }
            } else if (child.nodeType === 1) {
                return child;
            }
        }
        return null;
    }

    function parseStemParagraph(el, store) {
        if (!el || el.nodeType !== 1) return null;
        var tag = el.tagName ? el.tagName.toUpperCase() : "";
        if (tag !== "P") return null;

        var firstChild = getFirstMeaningfulChild(el);
        if (!firstChild || firstChild.nodeType !== 1) return null;
        var firstTag = firstChild.tagName ? firstChild.tagName.toUpperCase() : "";
        if (firstTag !== "STRONG" && firstTag !== "B") return null;

        var strongText = normalizeSpaces(firstChild.textContent);
        if (!strongText) return null;
        var fullText = normalizeSpaces(el.textContent);

        if (QUESTION_LABEL_ONLY_RE.test(strongText)) {
            var fullMatch = fullText.match(QUESTION_FULL_RE);
            if (fullMatch) {
                var candidateFull = normalizeReviewLabel(fullMatch[1] + " " + fullMatch[2], store);
                return {
                    kind: "question",
                    labelType: fullMatch[1],
                    number: fullMatch[2],
                    displayLabel: candidateFull
                };
            }
            return null;
        }

        var strongQuestionMatch = strongText.match(QUESTION_FULL_RE);
        if (strongQuestionMatch) {
            var candidateStrong = normalizeReviewLabel(strongQuestionMatch[1] + " " + strongQuestionMatch[2], store);
            return {
                kind: "question",
                labelType: strongQuestionMatch[1],
                number: strongQuestionMatch[2],
                displayLabel: candidateStrong
            };
        }

        if (MATERIAL_LABEL_RE.test(strongText)) {
            return { kind: "material" };
        }

        var subMatch = strongText.match(SUBQUESTION_LABEL_RE);
        if (subMatch) {
            return {
                kind: "subquestion",
                number: subMatch[1],
                displayLabel: normalizeReviewLabel("小题（" + subMatch[1] + "）", store)
            };
        }

        return null;
    }

    function isCanonicalAnswerWrapper(wrapper, answerSet) {
        if (!wrapper || wrapper.nodeType !== 1) return false;
        if (answerSet && !answerSet.has(wrapper)) return false;
        var kind = wrapper.getAttribute ? wrapper.getAttribute("data-cb-bq-kind") : "";
        if (kind !== "analysis" && kind !== "example") return false;

        var bq = typeof wrapper.querySelector === "function" ? wrapper.querySelector("blockquote") : null;
        if (!bq) return false;
        var firstLine = normalizeFirstHeadingLine(extractFirstLogicalLine(bq));
        if (!firstLine) return false;
        return STRICT_ANSWER_HEADING_RE.test(firstLine);
    }

    function sanitizeBlockKey(raw, blockIndex) {
        var cleaned = String(raw == null ? "" : raw)
            .trim()
            .replace(/[\s:]+/g, "-");
        return cleaned || ("md" + String(blockIndex + 1));
    }

    function isSkippableUtilityElement(el) {
        if (!el || el.nodeType !== 1) return true;
        if (el.getAttribute && (
            el.getAttribute("data-cb-bq-batch-bar") === "1" ||
            el.getAttribute("data-study-q-actions") === "1"
        )) {
            return true;
        }
        if (el.classList && (
            el.classList.contains("cb-bq-batch-bar") ||
            el.classList.contains("detail-study-q-actions")
        )) {
            return true;
        }
        return false;
    }

    function getDirectElementChildren(container) {
        var list = [];
        var nodes = container && container.childNodes ? container.childNodes : [];
        for (var i = 0; i < nodes.length; i++) {
            if (nodes[i].nodeType === 1) {
                list.push(nodes[i]);
            }
        }
        return list;
    }

    function scanQuestions(shellEl, blockquotesApi, store) {
        if (!shellEl || typeof shellEl.querySelector !== "function") return [];
        var articleStart = shellEl.querySelector("#article-start");
        if (!articleStart) return [];

        var answers = blockquotesApi && typeof blockquotesApi.getAnswers === "function"
            ? blockquotesApi.getAnswers()
            : [];
        if (!answers || answers.length === 0) return [];
        var answerSet = new Set(answers);

        var markdownBodies = Array.prototype.slice.call(
            articleStart.querySelectorAll(MARKDOWN_BODY_SELECTOR)
        );
        var results = [];

        for (var b = 0; b < markdownBodies.length; b++) {
            var bodyEl = markdownBodies[b];
            var blockContainer = typeof bodyEl.closest === "function"
                ? bodyEl.closest('[data-cb-block="markdown"]')
                : bodyEl.parentElement;
            var rawBlockId = blockContainer && blockContainer.getAttribute
                ? blockContainer.getAttribute("data-cb-block-id")
                : "";
            var blockKey = sanitizeBlockKey(rawBlockId, b);

            var children = getDirectElementChildren(bodyEl);
            var groupOrdinal = 0;
            var activeGroup = null;
            var pendingStem = null;

            for (var i = 0; i < children.length; i++) {
                var child = children[i];
                if (isSkippableUtilityElement(child)) continue;

                var tag = child.tagName ? child.tagName.toUpperCase() : "";
                if (HEADING_TAGS[tag]) {
                    activeGroup = null;
                    pendingStem = null;
                    continue;
                }

                if (answerSet.has(child)) {
                    if (pendingStem && isCanonicalAnswerWrapper(child, answerSet)) {
                        if (!activeGroup) {
                            groupOrdinal += 1;
                            activeGroup = { kind: "question", ordinal: groupOrdinal, subCount: 0, hasMaterial: false };
                        } else if (activeGroup.ordinal === null) {
                            groupOrdinal += 1;
                            activeGroup.ordinal = groupOrdinal;
                        }

                        var subOrdinal = 0;
                        if (pendingStem.isSub) {
                            activeGroup.subCount += 1;
                            subOrdinal = activeGroup.subCount;
                        }

                        var questionKey = "q1:" + blockKey + ":" + activeGroup.ordinal + ":" + subOrdinal;
                        var storeLabel = normalizeReviewLabel(pendingStem.displayLabel, store);
                        var uiLabel = storeLabel || (
                            subOrdinal > 0
                                ? "小题（" + subOrdinal + "）"
                                : "第 " + activeGroup.ordinal + " 题"
                        );
                        results.push({
                            questionKey: questionKey,
                            blockKey: blockKey,
                            questionOrdinal: activeGroup.ordinal,
                            subquestionOrdinal: subOrdinal,
                            label: uiLabel,
                            storeLabel: storeLabel,
                            stemEl: pendingStem.el,
                            stemNodes: pendingStem.nodes.slice(),
                            answerWrapper: child
                        });

                        pendingStem = null;
                        if (!subOrdinal) {
                            // 单题配对完成后关闭当前题组，避免后续孤立粗体段落误接
                            activeGroup = null;
                        }
                    } else {
                        // 非规范答案块（如技术文的「思路/推导/证明」）或孤立引用不配对，同时截断待配对题干
                        pendingStem = null;
                    }
                    continue;
                }

                var stemInfo = parseStemParagraph(child, store);
                if (stemInfo) {
                    if (stemInfo.kind === "question") {
                        activeGroup = { kind: "question", ordinal: null, subCount: 0, hasMaterial: false };
                        pendingStem = {
                            el: child,
                            nodes: [child],
                            isSub: false,
                            displayLabel: stemInfo.displayLabel
                        };
                        continue;
                    }
                    if (stemInfo.kind === "material") {
                        if (!activeGroup || activeGroup.kind !== "question" || activeGroup.subCount > 0) {
                            activeGroup = { kind: "material", ordinal: null, subCount: 0, hasMaterial: true };
                        } else {
                            activeGroup.hasMaterial = true;
                        }
                        pendingStem = null;
                        continue;
                    }
                    if (stemInfo.kind === "subquestion") {
                        if (activeGroup) {
                            var subLabelCandidate = (activeGroup.kind === "material" || activeGroup.hasMaterial)
                                ? normalizeReviewLabel("阅读材料 · 小题（" + stemInfo.number + "）", store)
                                : normalizeReviewLabel("小题（" + stemInfo.number + "）", store);
                            pendingStem = {
                                el: child,
                                nodes: [child],
                                isSub: true,
                                displayLabel: subLabelCandidate
                            };
                        }
                        continue;
                    }
                }

                if (pendingStem) {
                    pendingStem.nodes.push(child);
                }
            }
        }

        return results;
    }

    function getErrorNotice(reason) {
        if (reason === "storage_unavailable") {
            return "当前浏览器禁止本地存储，复习标记无法保存，不影响学习模式使用。";
        }
        if (reason === "quota_exceeded") {
            return "浏览器本地存储空间不足，本次复习标记未能保存。";
        }
        if (reason === "limit_exceeded") {
            return "本地复习标记已达 1,000 题上限，请先清理部分旧标记后再添加。";
        }
        if (reason === "corrupt_data" || reason === "unsupported_version") {
            return "本地复习记录格式异常，为避免误清暂未覆盖；清理站点本地存储后可恢复保存。";
        }
        if (reason === "reading_disabled") {
            return "当前页面为预览或非公开状态，暂不保存本地复习标记。";
        }
        return "";
    }

    function parseReviewHash(hashStr) {
        if (typeof hashStr !== "string" || hashStr.indexOf("#review=") !== 0) {
            return null;
        }
        var raw = hashStr.slice("#review=".length);
        if (!raw) {
            return {
                valid: false,
                reason: "empty_key",
                questionKey: "",
                revisionId: null,
                hasRevision: false
            };
        }
        var ampIdx = raw.indexOf("&");
        var encodedKey = ampIdx === -1 ? raw : raw.slice(0, ampIdx);
        var paramPart = ampIdx === -1 ? "" : raw.slice(ampIdx + 1);
        if (!encodedKey) {
            return {
                valid: false,
                reason: "empty_key",
                questionKey: "",
                revisionId: null,
                hasRevision: false
            };
        }
        var decodedKey;
        try {
            decodedKey = decodeURIComponent(encodedKey);
        } catch (_err) {
            return {
                valid: false,
                reason: "malformed_key",
                questionKey: "",
                revisionId: null,
                hasRevision: false
            };
        }
        decodedKey = String(decodedKey || "").trim();
        if (!decodedKey) {
            return {
                valid: false,
                reason: "empty_key",
                questionKey: "",
                revisionId: null,
                hasRevision: false
            };
        }

        var hasRevision = false;
        var revisionId = null;
        if (paramPart) {
            var pairs = paramPart.split("&");
            for (var i = 0; i < pairs.length; i++) {
                var pair = pairs[i];
                if (!pair) continue;
                var eqIdx = pair.indexOf("=");
                var k = eqIdx === -1 ? pair : pair.slice(0, eqIdx);
                var v = eqIdx === -1 ? "" : pair.slice(eqIdx + 1);
                if (k === "rev") {
                    if (hasRevision) {
                        return {
                            valid: false,
                            reason: "duplicate_revision",
                            questionKey: decodedKey,
                            revisionId: null,
                            hasRevision: true
                        };
                    }
                    hasRevision = true;
                    var decodedRev = v;
                    try {
                        decodedRev = decodeURIComponent(v);
                    } catch (_err2) {
                        decodedRev = "";
                    }
                    if (!STRICT_POS_INT_RE.test(decodedRev)) {
                        return {
                            valid: false,
                            reason: "invalid_revision",
                            questionKey: decodedKey,
                            revisionId: null,
                            hasRevision: true
                        };
                    }
                    revisionId = parsePositiveInt(decodedRev);
                    if (!revisionId) {
                        return {
                            valid: false,
                            reason: "invalid_revision",
                            questionKey: decodedKey,
                            revisionId: null,
                            hasRevision: true
                        };
                    }
                }
            }
        }

        return {
            valid: true,
            reason: "",
            questionKey: decodedKey,
            revisionId: revisionId,
            hasRevision: hasRevision
        };
    }

    function initDetailStudy(options) {
        var opts = options || {};
        var doc = opts.document || (typeof document !== "undefined" ? document : null);
        var win = opts.window || (typeof window !== "undefined" ? window : null);
        if (!doc || !win) return null;

        var shell = opts.shell || doc.querySelector("[data-detail-shell]");
        if (!shell) return null;

        var toolbar = shell.querySelector("[data-study-toolbar]");
        if (!toolbar) return null;

        var summaryEl = toolbar.querySelector("[data-study-summary]");
        var markedSummaryEl = toolbar.querySelector("[data-study-marked-summary]");
        var toggleBtn = toolbar.querySelector("[data-study-toggle]");
        var toggleLabelEl = toolbar.querySelector("[data-study-toggle-label]");
        var statusEl = toolbar.querySelector("[data-study-status]");
        var reviewBarEl = toolbar.querySelector("[data-study-review-bar]");
        var reviewPrevBtn = toolbar.querySelector("[data-study-review-prev]");
        var reviewCurrentBtn = toolbar.querySelector("[data-study-review-current]");
        var reviewCurrentLabelEl = toolbar.querySelector("[data-study-review-current-label]");
        var reviewNextBtn = toolbar.querySelector("[data-study-review-next]");
        var reviewCompleteBtn = toolbar.querySelector("[data-study-review-complete]");
        var reviewUndoBarEl = toolbar.querySelector("[data-study-review-undo-bar]");
        var reviewUndoTextEl = toolbar.querySelector("[data-study-review-undo-text]");
        var reviewUndoBtn = toolbar.querySelector("[data-study-review-undo]");
        var reviewDoneBarEl = toolbar.querySelector("[data-study-review-done-bar]");
        var reviewDoneUndoBtn = toolbar.querySelector("[data-study-review-done-undo]");
        var jumpNoticeEl = shell.querySelector("[data-study-jump-notice]");
        var jumpNoticeTextEl = jumpNoticeEl ? jumpNoticeEl.querySelector("[data-study-jump-notice-text]") : null;
        var jumpNoticeDismissBtn = jumpNoticeEl ? jumpNoticeEl.querySelector("[data-study-jump-notice-dismiss]") : null;

        var readingEnabled = shell.getAttribute("data-reading-enabled") === "1";
        var siteId = parsePositiveInt(shell.getAttribute("data-reading-site-id"));
        var pageId = parsePositiveInt(shell.getAttribute("data-reading-page-id"));
        var revisionId = parseNonNegativeInt(shell.getAttribute("data-reading-revision-id"), 0);

        function getBlockquotesApi() {
            return opts.blockquotes || win.MyBlogBlockquotes || null;
        }

        function getReadingStore() {
            return opts.store || win.MyBlogReadingStore || null;
        }

        function getDefaultStudyMode() {
            var rootEl = doc.documentElement;
            if (!rootEl) return "manual";
            var mode = (rootEl.dataset && rootEl.dataset.defaultStudyMode) ||
                (typeof rootEl.getAttribute === "function" ? rootEl.getAttribute("data-default-study-mode") : "");
            return mode === "auto" ? "auto" : "manual";
        }

        function canPersistReviews() {
            return Boolean(readingEnabled && siteId && pageId && getReadingStore());
        }

        function canUseContinuousReview() {
            return Boolean(state.active && readingEnabled && siteId && pageId && revisionId > 0 && getReadingStore());
        }

        var state = {
            active: false,
            questions: [],
            questionByKey: new Map(),
            questionMatchesByKey: new Map(),
            preStudyExpanded: new Map(),
            actionBars: new Map(),
            markedKeys: new Set(),
            markedEntriesByKey: new Map(),
            reviewCursorKey: null,
            undoSnapshot: null,
            reviewSessionCompleted: false,
            isMutatingReview: false,
            hasHandledAutoEnter: false,
            userExited: false,
            storageError: "",
            statusMessage: "",
            unsubscribeStore: null,
            pulseTimer: null,
            pulsedStem: null,
            lastFocusedHash: "",
            lastFocusedStem: null
        };

        function ensureJumpNoticeEl() {
            if (jumpNoticeEl) return jumpNoticeEl;
            var notice = doc.createElement("div");
            notice.className = "detail-study-jump-notice";
            notice.setAttribute("data-study-jump-notice", "1");
            notice.setAttribute("role", "status");
            notice.setAttribute("aria-live", "polite");
            notice.setAttribute("aria-atomic", "true");
            notice.hidden = true;

            var main = doc.createElement("div");
            main.className = "detail-study-jump-notice-main";
            var text = doc.createElement("span");
            text.className = "detail-study-jump-notice-text";
            text.setAttribute("data-study-jump-notice-text", "1");
            main.appendChild(text);
            notice.appendChild(main);

            var dismissBtn = doc.createElement("button");
            dismissBtn.type = "button";
            dismissBtn.className = "detail-reading-dismiss-btn detail-study-jump-notice-dismiss";
            dismissBtn.setAttribute("data-study-jump-notice-dismiss", "1");
            dismissBtn.setAttribute("aria-label", "关闭复习定位提示");
            dismissBtn.textContent = "知道了";
            dismissBtn.addEventListener("click", onJumpNoticeDismiss);
            notice.appendChild(dismissBtn);

            var articleStart = shell.querySelector("#article-start");
            if (articleStart && articleStart.parentNode) {
                articleStart.parentNode.insertBefore(notice, articleStart);
            } else {
                shell.appendChild(notice);
            }

            jumpNoticeEl = notice;
            jumpNoticeTextEl = text;
            jumpNoticeDismissBtn = dismissBtn;
            return notice;
        }

        function showJumpNotice(message) {
            var notice = ensureJumpNoticeEl();
            if (jumpNoticeTextEl) {
                jumpNoticeTextEl.textContent = message;
            } else {
                notice.textContent = message;
            }
            notice.hidden = false;
        }

        function hideJumpNotice() {
            if (!jumpNoticeEl) return;
            jumpNoticeEl.hidden = true;
            if (jumpNoticeTextEl) {
                jumpNoticeTextEl.textContent = "";
            }
        }

        function onJumpNoticeDismiss() {
            hideJumpNotice();
            var articleStart = shell.querySelector("#article-start");
            if (articleStart && typeof articleStart.focus === "function") {
                try {
                    articleStart.focus({ preventScroll: true });
                } catch (_err) {
                    articleStart.focus();
                }
            }
        }

        function setStatus(message, isWarning) {
            state.statusMessage = message || "";
            if (!statusEl) return;
            statusEl.textContent = state.statusMessage;
            if (statusEl.classList) {
                statusEl.classList.toggle("is-warning", Boolean(isWarning && state.statusMessage));
            }
        }

        function loadMarkedReviewsFromStore() {
            state.markedKeys = new Set();
            state.markedEntriesByKey = new Map();
            state.storageError = "";
            if (!canPersistReviews()) {
                return;
            }
            var store = getReadingStore();
            var res = store.listReviews(siteId, { page_id: pageId, revision_id: revisionId });
            if (!res.ok) {
                state.storageError = res.reason || "storage_unavailable";
                return;
            }
            for (var i = 0; i < res.items.length; i++) {
                var entry = res.items[i];
                state.markedKeys.add(entry.question_key);
                state.markedEntriesByKey.set(entry.question_key, entry);
            }
        }

        function countMarkedInCurrentQuestions() {
            var count = 0;
            for (var i = 0; i < state.questions.length; i++) {
                if (state.markedKeys.has(state.questions[i].questionKey)) {
                    count += 1;
                }
            }
            return count;
        }

        function isQuestionNodeConnected(q) {
            if (!q || !q.stemEl || !q.answerWrapper) return false;
            var articleStart = shell.querySelector("#article-start");
            if (!articleStart || typeof articleStart.contains !== "function") return false;
            return Boolean(articleStart.contains(q.stemEl) && articleStart.contains(q.answerWrapper));
        }

        function deriveReviewQueue() {
            if (!canUseContinuousReview()) {
                return [];
            }
            var queue = [];
            for (var i = 0; i < state.questions.length; i++) {
                var q = state.questions[i];
                if (!state.markedKeys.has(q.questionKey)) continue;
                var matches = state.questionMatchesByKey.get(q.questionKey) || [];
                if (matches.length !== 1) continue;
                if (!isQuestionNodeConnected(q)) continue;
                queue.push(q);
            }
            return queue;
        }

        function findQuestionIndexInQueue(queue, questionKey) {
            if (!questionKey) return -1;
            for (var i = 0; i < queue.length; i++) {
                if (queue[i].questionKey === questionKey) {
                    return i;
                }
            }
            return -1;
        }

        function pickNextCursorFromTransition(beforeQueue, beforeIdx, afterQueue) {
            if (!afterQueue || afterQueue.length === 0) {
                return null;
            }
            var afterKeys = new Set();
            for (var a = 0; a < afterQueue.length; a++) {
                afterKeys.add(afterQueue[a].questionKey);
            }
            if (beforeQueue && beforeIdx >= 0) {
                for (var nextIdx = beforeIdx + 1; nextIdx < beforeQueue.length; nextIdx++) {
                    var succKey = beforeQueue[nextIdx].questionKey;
                    if (afterKeys.has(succKey)) {
                        return afterQueue[findQuestionIndexInQueue(afterQueue, succKey)];
                    }
                }
                for (var prevIdx = beforeIdx - 1; prevIdx >= 0; prevIdx--) {
                    var predKey = beforeQueue[prevIdx].questionKey;
                    if (afterKeys.has(predKey)) {
                        return afterQueue[findQuestionIndexInQueue(afterQueue, predKey)];
                    }
                }
            }
            return afterQueue[0];
        }

        function clearCurrentReviewHighlights() {
            for (var i = 0; i < state.questions.length; i++) {
                var stem = state.questions[i] && state.questions[i].stemEl;
                if (stem && stem.classList) {
                    stem.classList.remove("is-current-review");
                }
            }
        }

        function focusQuestionStem(q) {
            if (!q || !q.stemEl) return false;
            if (!isQuestionNodeConnected(q)) return false;

            // 防剧透硬约束：无论何种切题/定位/撤销恢复，均先强制折叠答案再聚焦题干
            var bqApi = getBlockquotesApi();
            if (bqApi && typeof bqApi.setExpanded === "function" && q.answerWrapper) {
                bqApi.setExpanded(q.answerWrapper, false);
            }

            var stem = q.stemEl;
            if (typeof stem.scrollIntoView === "function") {
                var reduceMotion = Boolean(
                    win.matchMedia && win.matchMedia("(prefers-reduced-motion: reduce)").matches
                );
                try {
                    stem.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "center" });
                } catch (_err) {
                    stem.scrollIntoView();
                }
            }
            if (stem.setAttribute) {
                stem.setAttribute("tabindex", "-1");
            }
            if (typeof stem.focus === "function") {
                try {
                    stem.focus({ preventScroll: true });
                } catch (_err) {
                    stem.focus();
                }
            }
            if (stem.classList) {
                if (state.pulsedStem && state.pulsedStem !== stem && state.pulsedStem.classList) {
                    state.pulsedStem.classList.remove("detail-study-review-target");
                }
                stem.classList.remove("detail-study-review-target");
                stem.classList.add("detail-study-review-target");
                state.pulsedStem = stem;
                if (state.pulseTimer) {
                    win.clearTimeout(state.pulseTimer);
                }
                state.pulseTimer = win.setTimeout(function () {
                    if (stem.classList) {
                        stem.classList.remove("detail-study-review-target");
                    }
                    if (state.pulsedStem === stem) {
                        state.pulsedStem = null;
                    }
                    state.pulseTimer = null;
                }, 1600);
            }
            return true;
        }

        function syncContinuousReviewUi() {
            clearCurrentReviewHighlights();
            var queue = deriveReviewQueue();
            var currentIdx = -1;
            var currentQ = null;

            if (queue.length > 0) {
                currentIdx = findQuestionIndexInQueue(queue, state.reviewCursorKey);
                if (currentIdx === -1) {
                    currentIdx = 0;
                    state.reviewCursorKey = queue[0].questionKey;
                }
                currentQ = queue[currentIdx];
                if (currentQ && currentQ.stemEl && currentQ.stemEl.classList) {
                    currentQ.stemEl.classList.add("is-current-review");
                }
            } else {
                state.reviewCursorKey = null;
            }

            var showReviewBar = Boolean(state.active && queue.length > 0);
            var showDoneBar = Boolean(state.active && state.reviewSessionCompleted && queue.length === 0);
            var showUndoBar = Boolean(state.active && state.undoSnapshot && !showDoneBar);

            if (reviewBarEl) {
                reviewBarEl.hidden = !showReviewBar;
            }
            if (showReviewBar && currentQ) {
                if (reviewPrevBtn) {
                    reviewPrevBtn.disabled = currentIdx <= 0;
                }
                if (reviewNextBtn) {
                    reviewNextBtn.disabled = currentIdx >= queue.length - 1;
                }
                var progressLabel = (currentIdx + 1) + "/" + queue.length + " · " + currentQ.label;
                if (reviewCurrentLabelEl) {
                    reviewCurrentLabelEl.textContent = progressLabel;
                } else if (reviewCurrentBtn) {
                    reviewCurrentBtn.textContent = progressLabel;
                }
                if (reviewCurrentBtn) {
                    reviewCurrentBtn.setAttribute(
                        "aria-label",
                        "定位当前待复习题：" + currentQ.label + "（第 " + (currentIdx + 1) + " 题，共 " + queue.length + " 题）"
                    );
                }
                if (reviewCompleteBtn) {
                    reviewCompleteBtn.disabled = Boolean(state.isMutatingReview);
                }
            }

            if (reviewUndoBarEl) {
                reviewUndoBarEl.hidden = !showUndoBar;
                if (reviewUndoTextEl) {
                    reviewUndoTextEl.textContent = showUndoBar && state.undoSnapshot
                        ? "已完成「" + state.undoSnapshot.label + "」的复习"
                        : "";
                }
                if (reviewUndoBtn) {
                    reviewUndoBtn.disabled = Boolean(state.isMutatingReview);
                }
            }

            if (reviewDoneBarEl) {
                reviewDoneBarEl.hidden = !showDoneBar;
                if (reviewDoneUndoBtn) {
                    reviewDoneUndoBtn.hidden = !(showDoneBar && state.undoSnapshot);
                    reviewDoneUndoBtn.disabled = Boolean(state.isMutatingReview);
                }
            }

            if (toolbar.classList) {
                toolbar.classList.toggle("is-review-sticky", Boolean(showReviewBar || showUndoBar || showDoneBar));
            }
        }

        function syncToolbarUi() {
            var total = state.questions.length;
            if (total === 0) {
                toolbar.hidden = true;
                syncContinuousReviewUi();
                return;
            }
            toolbar.hidden = false;
            if (toolbar.classList) {
                toolbar.classList.toggle("is-study-active", state.active);
            }

            if (summaryEl) {
                summaryEl.textContent = state.active
                    ? "学习模式已开启 · 共 " + total + " 道题"
                    : "本文含 " + total + " 道可练习题";
            }

            var markedCount = countMarkedInCurrentQuestions();
            if (markedSummaryEl) {
                if (markedCount > 0) {
                    markedSummaryEl.textContent = "已标记复习 " + markedCount + " 题";
                    markedSummaryEl.hidden = false;
                } else {
                    markedSummaryEl.textContent = "";
                    markedSummaryEl.hidden = true;
                }
            }

            if (toggleBtn) {
                toggleBtn.setAttribute("aria-pressed", state.active ? "true" : "false");
                if (toggleBtn.classList) {
                    toggleBtn.classList.toggle("is-active", state.active);
                }
            }
            if (toggleLabelEl) {
                toggleLabelEl.textContent = state.active ? "退出学习模式" : "进入学习模式";
            }

            if (state.storageError && !state.statusMessage) {
                setStatus(getErrorNotice(state.storageError), true);
            }
            syncContinuousReviewUi();
        }

        function syncReviewButtonState(q, btn) {
            if (!btn) return;
            var isMarked = state.markedKeys.has(q.questionKey);
            btn.setAttribute("aria-pressed", isMarked ? "true" : "false");
            if (btn.classList) {
                btn.classList.toggle("is-marked", isMarked);
            }
            var labelSpan = btn.querySelector("[data-study-review-label]");
            if (labelSpan) {
                labelSpan.textContent = isMarked ? "已标记复习" : "标记复习";
            }
            if (q.stemEl && q.stemEl.setAttribute) {
                if (isMarked) {
                    q.stemEl.setAttribute("data-study-marked", "1");
                } else if (q.stemEl.removeAttribute) {
                    q.stemEl.removeAttribute("data-study-marked");
                }
            }
        }

        function syncAllReviewButtons() {
            for (var i = 0; i < state.questions.length; i++) {
                var q = state.questions[i];
                var bar = state.actionBars.get(q.questionKey);
                var btn = bar ? bar.querySelector("[data-study-review-btn]") : null;
                syncReviewButtonState(q, btn);
            }
            syncToolbarUi();
        }

        function handleReviewToggle(q, btn) {
            if (state.isMutatingReview) return;
            if (!canPersistReviews()) {
                var reason = readingEnabled ? "storage_unavailable" : "reading_disabled";
                setStatus(getErrorNotice(reason), true);
                return;
            }
            var store = getReadingStore();
            var currentlyMarked = state.markedKeys.has(q.questionKey);
            var beforeQueue = deriveReviewQueue();
            var beforeIdx = findQuestionIndexInQueue(beforeQueue, state.reviewCursorKey);
            var res;
            state.isMutatingReview = true;
            try {
                if (currentlyMarked) {
                    res = store.removeReview(siteId, {
                        page_id: pageId,
                        revision_id: revisionId,
                        question_key: q.questionKey
                    });
                } else {
                    var addEntry = {
                        page_id: pageId,
                        revision_id: revisionId,
                        question_key: q.questionKey
                    };
                    if (q.storeLabel) {
                        addEntry.label = q.storeLabel;
                    }
                    res = store.addReview(siteId, addEntry);
                }
            } finally {
                state.isMutatingReview = false;
            }

            if (!res.ok) {
                state.storageError = res.reason || "storage_unavailable";
                setStatus(getErrorNotice(state.storageError), true);
                syncReviewButtonState(q, btn);
                syncToolbarUi();
                return;
            }

            state.storageError = "";
            if (currentlyMarked) {
                loadMarkedReviewsFromStore();
                if (state.reviewCursorKey === q.questionKey) {
                    var afterQueue = deriveReviewQueue();
                    var nextTarget = pickNextCursorFromTransition(beforeQueue, beforeIdx, afterQueue);
                    state.reviewCursorKey = nextTarget ? nextTarget.questionKey : null;
                }
                setStatus("已取消「" + q.label + "」的复习标记。", false);
            } else {
                loadMarkedReviewsFromStore();
                state.reviewSessionCompleted = false;
                if (state.undoSnapshot && state.undoSnapshot.questionKey === q.questionKey) {
                    state.undoSnapshot = null;
                }
                if (!state.reviewCursorKey) {
                    state.reviewCursorKey = q.questionKey;
                }
                setStatus("已将「" + q.label + "」标记为待复习。", false);
            }
            syncReviewButtonState(q, btn);
            syncToolbarUi();
        }

        function navigateReviewQueue(step) {
            if (!canUseContinuousReview()) return false;
            var queue = deriveReviewQueue();
            if (queue.length === 0) {
                syncContinuousReviewUi();
                return false;
            }
            var currentIdx = findQuestionIndexInQueue(queue, state.reviewCursorKey);
            if (currentIdx === -1) {
                currentIdx = 0;
            }
            var targetIdx = step === 0 ? currentIdx : currentIdx + step;
            if (targetIdx < 0 || targetIdx >= queue.length) {
                syncContinuousReviewUi();
                return false;
            }
            var targetQ = queue[targetIdx];
            state.reviewCursorKey = targetQ.questionKey;
            syncContinuousReviewUi();
            return focusQuestionStem(targetQ);
        }

        function prevReviewQuestion() {
            return navigateReviewQueue(-1);
        }

        function nextReviewQuestion() {
            return navigateReviewQueue(1);
        }

        function focusCurrentReviewQuestion() {
            return navigateReviewQueue(0);
        }

        function completeCurrentReview() {
            if (state.isMutatingReview) return false;
            if (!canUseContinuousReview()) {
                if (state.active) {
                    var reason = readingEnabled ? "storage_unavailable" : "reading_disabled";
                    setStatus(getErrorNotice(reason), true);
                }
                return false;
            }

            var beforeQueue = deriveReviewQueue();
            if (beforeQueue.length === 0) {
                syncContinuousReviewUi();
                return false;
            }
            var currentIdx = findQuestionIndexInQueue(beforeQueue, state.reviewCursorKey);
            if (currentIdx === -1) {
                currentIdx = 0;
            }
            var currentQ = beforeQueue[currentIdx];
            var store = getReadingStore();
            var succeeded = false;
            var nextTarget = null;

            state.isMutatingReview = true;
            try {
                // 写前重读当前站点本篇本版本的原始记录，确保撤销快照完整保留原 marked_at 与合法白名单 label
                var latestRes = store.listReviews(siteId, { page_id: pageId, revision_id: revisionId });
                if (!latestRes || !latestRes.ok) {
                    state.storageError = (latestRes && latestRes.reason) || "storage_unavailable";
                    setStatus(getErrorNotice(state.storageError), true);
                } else {
                    var rawEntry = null;
                    for (var i = 0; i < latestRes.items.length; i++) {
                        var item = latestRes.items[i];
                        if (
                            item.page_id === pageId &&
                            item.revision_id === revisionId &&
                            item.question_key === currentQ.questionKey
                        ) {
                            rawEntry = item;
                            break;
                        }
                    }

                    if (!rawEntry) {
                        loadMarkedReviewsFromStore();
                        var syncedQueue = deriveReviewQueue();
                        var syncedTarget = pickNextCursorFromTransition(beforeQueue, currentIdx, syncedQueue);
                        state.reviewCursorKey = syncedTarget ? syncedTarget.questionKey : null;
                        setStatus("「" + currentQ.label + "」已不在当前待复习队列中。", false);
                    } else {
                        var snapshotEntry = {
                            page_id: rawEntry.page_id,
                            revision_id: rawEntry.revision_id,
                            question_key: rawEntry.question_key,
                            marked_at: rawEntry.marked_at
                        };
                        var validLabel = normalizeReviewLabel(rawEntry.label, store);
                        if (validLabel) {
                            snapshotEntry.label = validLabel;
                        }

                        var removeRes = store.removeReview(siteId, {
                            page_id: pageId,
                            revision_id: revisionId,
                            question_key: currentQ.questionKey
                        });

                        if (!removeRes || !removeRes.ok) {
                            state.storageError = (removeRes && removeRes.reason) || "storage_unavailable";
                            setStatus(getErrorNotice(state.storageError), true);
                        } else if (!removeRes.removed) {
                            loadMarkedReviewsFromStore();
                            var fallbackQueue = deriveReviewQueue();
                            if (findQuestionIndexInQueue(fallbackQueue, currentQ.questionKey) === -1) {
                                var fallbackTarget = pickNextCursorFromTransition(beforeQueue, currentIdx, fallbackQueue);
                                state.reviewCursorKey = fallbackTarget ? fallbackTarget.questionKey : null;
                            }
                            setStatus("「" + currentQ.label + "」已不在当前待复习队列中。", false);
                        } else {
                            state.storageError = "";
                            loadMarkedReviewsFromStore();
                            state.undoSnapshot = {
                                entry: snapshotEntry,
                                label: currentQ.label,
                                questionKey: currentQ.questionKey
                            };

                            var afterQueue = deriveReviewQueue();
                            nextTarget = pickNextCursorFromTransition(beforeQueue, currentIdx, afterQueue);
                            if (nextTarget) {
                                state.reviewCursorKey = nextTarget.questionKey;
                                state.reviewSessionCompleted = false;
                                setStatus("", false);
                            } else {
                                state.reviewCursorKey = null;
                                state.reviewSessionCompleted = true;
                                setStatus("", false);
                            }
                            succeeded = true;
                        }
                    }
                }
            } finally {
                state.isMutatingReview = false;
            }

            syncAllReviewButtons();
            if (succeeded && nextTarget) {
                focusQuestionStem(nextTarget);
            }
            return succeeded;
        }

        function undoLastCompletedReview() {
            if (state.isMutatingReview) return false;
            if (!state.active || !state.undoSnapshot || !canUseContinuousReview()) {
                return false;
            }

            var snap = state.undoSnapshot;
            var store = getReadingStore();
            var restored = false;

            state.isMutatingReview = true;
            try {
                // 写前重读：若其他标签页已重新标记该题，保留最新标记而不以旧快照覆盖
                var listRes = store.listReviews(siteId, {
                    page_id: pageId,
                    revision_id: revisionId,
                });
                if (!listRes || !listRes.ok) {
                    state.storageError = (listRes && listRes.reason) || "storage_unavailable";
                    setStatus(getErrorNotice(state.storageError), true);
                } else {
                    var alreadyMarked = false;
                    var existingItems = Array.isArray(listRes.items) ? listRes.items : [];
                    for (var i = 0; i < existingItems.length; i++) {
                        var item = existingItems[i];
                        if (item && item.question_key === snap.questionKey) {
                            alreadyMarked = true;
                            break;
                        }
                    }
                    if (alreadyMarked) {
                        state.storageError = "";
                        state.undoSnapshot = null;
                        state.reviewSessionCompleted = false;
                        loadMarkedReviewsFromStore();
                        state.reviewCursorKey = snap.questionKey;
                        setStatus("「" + snap.label + "」已在其他页面重新标记，已保留最新标记。", false);
                        restored = true;
                    } else {
                        var addRes = store.addReview(siteId, snap.entry);
                        if (!addRes || !addRes.ok) {
                            state.storageError = (addRes && addRes.reason) || "storage_unavailable";
                            setStatus(getErrorNotice(state.storageError), true);
                        } else {
                            state.storageError = "";
                            state.undoSnapshot = null;
                            state.reviewSessionCompleted = false;
                            loadMarkedReviewsFromStore();
                            state.reviewCursorKey = snap.questionKey;
                            setStatus("已撤销，已恢复「" + snap.label + "」至待复习队列。", false);
                            restored = true;
                        }
                    }
                }
            } finally {
                state.isMutatingReview = false;
            }

            syncAllReviewButtons();
            if (restored) {
                var queue = deriveReviewQueue();
                var idx = findQuestionIndexInQueue(queue, snap.questionKey);
                if (idx !== -1) {
                    focusQuestionStem(queue[idx]);
                }
            }
            return restored;
        }

        function attachStudyDecorationsForQuestion(q) {
            if (q.stemEl) {
                q.stemEl.setAttribute("data-study-question-key", q.questionKey);
                if (q.stemEl.classList) {
                    q.stemEl.classList.add("detail-study-stem");
                }
            }
            for (var n = 0; n < q.stemNodes.length; n++) {
                if (q.stemNodes[n] && q.stemNodes[n].classList) {
                    q.stemNodes[n].classList.add("detail-study-question-node");
                }
            }

            if (state.actionBars.has(q.questionKey)) {
                var existingBar = state.actionBars.get(q.questionKey);
                syncReviewButtonState(q, existingBar.querySelector("[data-study-review-btn]"));
                return;
            }

            // 独立兄弟操作行：置于答案折叠块之前，绝不嵌套在 .cb-bq-header 或 .cb-bq-collapsible 内
            var bar = doc.createElement("div");
            bar.className = "detail-study-q-actions";
            bar.setAttribute("data-study-q-actions", "1");
            bar.setAttribute("data-question-key", q.questionKey);

            var tagSpan = doc.createElement("span");
            tagSpan.className = "detail-study-q-label";
            tagSpan.textContent = q.label;

            var btn = doc.createElement("button");
            btn.type = "button";
            btn.className = "detail-study-review-btn";
            btn.setAttribute("data-study-review-btn", "1");
            btn.setAttribute("data-question-key", q.questionKey);
            btn.setAttribute("aria-pressed", "false");
            var starIcon = createStarIconNode(doc, shell);
            if (starIcon) {
                btn.appendChild(starIcon);
            }
            var btnLabelSpan = doc.createElement("span");
            btnLabelSpan.setAttribute("data-study-review-label", "");
            btnLabelSpan.textContent = "标记复习";
            btn.appendChild(btnLabelSpan);

            btn.addEventListener("click", function () {
                handleReviewToggle(q, btn);
            });

            bar.appendChild(tagSpan);
            bar.appendChild(btn);

            if (q.answerWrapper && q.answerWrapper.parentNode) {
                q.answerWrapper.parentNode.insertBefore(bar, q.answerWrapper);
            }
            state.actionBars.set(q.questionKey, bar);
            syncReviewButtonState(q, btn);
        }

        function detachAllStudyDecorations() {
            state.actionBars.forEach(function (bar) {
                if (bar && bar.parentNode) {
                    bar.parentNode.removeChild(bar);
                }
            });
            state.actionBars.clear();

            for (var i = 0; i < state.questions.length; i++) {
                var q = state.questions[i];
                if (q.stemEl) {
                    if (q.stemEl.classList) {
                        q.stemEl.classList.remove("detail-study-stem");
                    }
                    if (q.stemEl.removeAttribute) {
                        q.stemEl.removeAttribute("data-study-marked");
                    }
                }
                for (var n = 0; n < q.stemNodes.length; n++) {
                    if (q.stemNodes[n] && q.stemNodes[n].classList) {
                        q.stemNodes[n].classList.remove("detail-study-question-node");
                    }
                }
            }
        }

        function isHashTargetingInsideWrapper(wrapper) {
            var hash = win.location && typeof win.location.hash === "string" ? win.location.hash : "";
            if (!hash || hash.length < 2 || hash.indexOf("#review=") === 0) {
                return false;
            }
            var targetId = "";
            try {
                targetId = decodeURIComponent(hash.slice(1));
            } catch (_err) {
                targetId = hash.slice(1);
            }
            if (!targetId || typeof doc.getElementById !== "function") return false;
            var target = doc.getElementById(targetId);
            if (!target) return false;
            return typeof wrapper.contains === "function" ? wrapper.contains(target) : false;
        }

        function enterStudyMode(enterOpts) {
            if (state.questions.length === 0) return false;
            if (state.active) return true;
            var bqApi = getBlockquotesApi();
            if (!bqApi) return false;

            loadMarkedReviewsFromStore();
            state.preStudyExpanded.clear();
            state.undoSnapshot = null;
            state.reviewSessionCompleted = false;

            for (var i = 0; i < state.questions.length; i++) {
                var q = state.questions[i];
                var wasExpanded = typeof bqApi.isExpanded === "function"
                    ? Boolean(bqApi.isExpanded(q.answerWrapper))
                    : false;
                state.preStudyExpanded.set(q.answerWrapper, wasExpanded);

                if (!isHashTargetingInsideWrapper(q.answerWrapper)) {
                    bqApi.setExpanded(q.answerWrapper, false);
                }
                attachStudyDecorationsForQuestion(q);
            }

            state.active = true;
            shell.setAttribute("data-study-mode", "active");
            if (shell.classList) {
                shell.classList.add("is-study-mode");
            }

            // 若刚通过 #review= 定位到当前待复习题，优先以该题作为连续复习起点
            var initialQueue = deriveReviewQueue();
            var focusedKey = null;
            if (state.lastFocusedStem) {
                for (var k = 0; k < initialQueue.length; k++) {
                    if (initialQueue[k].stemEl === state.lastFocusedStem) {
                        focusedKey = initialQueue[k].questionKey;
                        break;
                    }
                }
            }
            state.reviewCursorKey = focusedKey || (initialQueue.length > 0 ? initialQueue[0].questionKey : null);

            if (state.storageError) {
                setStatus(getErrorNotice(state.storageError), true);
            } else if (!(enterOpts && enterOpts.silent)) {
                setStatus("已进入学习模式，所有题解已收起以便自测。", false);
            } else {
                setStatus("", false);
            }
            syncToolbarUi();
            return true;
        }

        function exitStudyMode(exitOpts) {
            if (!state.active) return false;
            var bqApi = getBlockquotesApi();

            state.reviewCursorKey = null;
            state.undoSnapshot = null;
            state.reviewSessionCompleted = false;
            clearCurrentReviewHighlights();
            if (state.pulseTimer) {
                win.clearTimeout(state.pulseTimer);
                state.pulseTimer = null;
            }
            if (state.pulsedStem && state.pulsedStem.classList) {
                state.pulsedStem.classList.remove("detail-study-review-target");
            }
            state.pulsedStem = null;

            if (bqApi && typeof bqApi.setExpanded === "function") {
                state.preStudyExpanded.forEach(function (wasExpanded, wrapper) {
                    bqApi.setExpanded(wrapper, wasExpanded);
                });
            }
            state.preStudyExpanded.clear();
            detachAllStudyDecorations();

            state.active = false;
            if (shell.removeAttribute) {
                shell.removeAttribute("data-study-mode");
            }
            if (shell.classList) {
                shell.classList.remove("is-study-mode");
            }

            if (!(exitOpts && exitOpts.silent)) {
                setStatus("已退出学习模式，原有解析展开状态已恢复。", false);
            }
            syncToolbarUi();
            return true;
        }

        function toggleStudyMode() {
            if (state.active) {
                state.userExited = true;
                exitStudyMode();
            } else {
                enterStudyMode();
            }
        }

        function focusReviewHash() {
            var hash = win.location && typeof win.location.hash === "string" ? win.location.hash : "";
            var parsed = parseReviewHash(hash);
            if (!parsed) {
                // 普通锚点或空哈希：保留浏览器原生锚点行为，隐藏旧的定位失败提示
                hideJumpNotice();
                state.lastFocusedHash = "";
                state.lastFocusedStem = null;
                return false;
            }

            if (!parsed.valid) {
                showJumpNotice("未能定位原复习题，复习链接格式无效或已过期。请在当前文章中重新确认并标记。");
                return false;
            }

            // 带显式 &rev= 的新格式：版本不匹配或当前页面版本未知时直接阻止跳题，防止竞态跳错题
            if (parsed.hasRevision) {
                if (!revisionId || revisionId <= 0 || parsed.revisionId !== revisionId) {
                    showJumpNotice("未能定位原复习题，文章内容可能已经更新。请在当前文章中重新确认并标记。");
                    return false;
                }
            } else {
                // 兼容旧版无 &rev= 链接的保守守卫（fail-safe）：
                // 仅当本机存储能够明确证明当前页面版本存在对应标记、且无任何其他版本同题键冲突时才允许跳题；
                // 无可证当前版本记录、存储不可用、当前版本未知或存在旧版冲突时一律安全降级提示而不跳题。
                if (!readingEnabled || !revisionId || revisionId <= 0 || !canPersistReviews()) {
                    showJumpNotice("未能确认原复习题所属版本，为避免跳错题已取消自动定位。请在当前文章中重新确认并标记。");
                    return false;
                }
                var store = getReadingStore();
                var pageReviews = store.listReviews(siteId, { page_id: pageId });
                if (!pageReviews || !pageReviews.ok || !Array.isArray(pageReviews.items)) {
                    showJumpNotice("未能确认原复习题所属版本，为避免跳错题已取消自动定位。请在当前文章中重新确认并标记。");
                    return false;
                }
                var hasCurrentMatch = false;
                var hasOtherRevMatch = false;
                for (var r = 0; r < pageReviews.items.length; r++) {
                    var item = pageReviews.items[r];
                    if (item.question_key !== parsed.questionKey) continue;
                    if (item.revision_id === revisionId) {
                        hasCurrentMatch = true;
                    } else {
                        hasOtherRevMatch = true;
                    }
                }
                if (!hasCurrentMatch || hasOtherRevMatch) {
                    showJumpNotice("未能定位原复习题，文章内容可能已经更新。请在当前文章中重新确认并标记。");
                    return false;
                }
            }

            var matches = state.questionMatchesByKey.get(parsed.questionKey) || [];
            if (matches.length === 0) {
                showJumpNotice("未能定位原复习题，文章内容可能已经调整。请在当前文章中重新确认并标记。");
                return false;
            }
            if (matches.length > 1) {
                showJumpNotice("未能唯一定位原复习题，文章中存在重复题组标识。请在当前文章中手动核对对应题目。");
                return false;
            }

            var q = matches[0];
            if (!q || !q.stemEl) {
                showJumpNotice("未能定位原复习题，文章内容可能已经调整。请在当前文章中重新确认并标记。");
                return false;
            }

            hideJumpNotice();

            if (state.lastFocusedHash === hash && state.lastFocusedStem === q.stemEl) {
                var bqApiSame = getBlockquotesApi();
                if (bqApiSame && typeof bqApiSame.setExpanded === "function" && q.answerWrapper) {
                    bqApiSame.setExpanded(q.answerWrapper, false);
                }
                return true;
            }
            state.lastFocusedHash = hash;
            state.lastFocusedStem = q.stemEl;

            focusQuestionStem(q);
            if (state.active) {
                var queue = deriveReviewQueue();
                if (findQuestionIndexInQueue(queue, q.questionKey) !== -1) {
                    state.reviewCursorKey = q.questionKey;
                    syncContinuousReviewUi();
                }
            }
            return true;
        }

        function rescan() {
            var bqApi = getBlockquotesApi();
            if (!bqApi) {
                state.questions = [];
                state.questionByKey.clear();
                state.questionMatchesByKey.clear();
                focusReviewHash();
                return [];
            }

            var found = scanQuestions(shell, bqApi, getReadingStore());
            state.questions = found;
            state.questionByKey.clear();
            state.questionMatchesByKey.clear();
            for (var i = 0; i < found.length; i++) {
                var q = found[i];
                state.questionByKey.set(q.questionKey, q);
                var matchList = state.questionMatchesByKey.get(q.questionKey);
                if (!matchList) {
                    matchList = [];
                    state.questionMatchesByKey.set(q.questionKey, matchList);
                }
                matchList.push(q);
                if (q.stemEl && q.stemEl.setAttribute) {
                    q.stemEl.setAttribute("data-study-question-key", q.questionKey);
                }
            }

            loadMarkedReviewsFromStore();

            if (found.length === 0) {
                if (state.active) {
                    exitStudyMode({ silent: true });
                }
                toolbar.hidden = true;
                focusReviewHash();
                return found;
            }

            if (state.active) {
                // 已在学习模式中遇到动态新增题目时，仅补充快照与按钮，不重置已有题目的快照
                for (var j = 0; j < found.length; j++) {
                    var item = found[j];
                    if (!state.preStudyExpanded.has(item.answerWrapper)) {
                        var wasExpanded = typeof bqApi.isExpanded === "function"
                            ? Boolean(bqApi.isExpanded(item.answerWrapper))
                            : false;
                        state.preStudyExpanded.set(item.answerWrapper, wasExpanded);
                        if (!isHashTargetingInsideWrapper(item.answerWrapper)) {
                            bqApi.setExpanded(item.answerWrapper, false);
                        }
                    }
                    attachStudyDecorationsForQuestion(item);
                }
                syncToolbarUi();
            } else {
                syncToolbarUi();
                if (!state.hasHandledAutoEnter) {
                    state.hasHandledAutoEnter = true;
                    if (!state.userExited && getDefaultStudyMode() === "auto") {
                        enterStudyMode({ silent: true });
                    }
                }
            }

            focusReviewHash();
            return found;
        }

        function onToggleClick() {
            toggleStudyMode();
        }

        function onReviewPrevClick() {
            prevReviewQuestion();
        }

        function onReviewNextClick() {
            nextReviewQuestion();
        }

        function onReviewCurrentClick() {
            focusCurrentReviewQuestion();
        }

        function onReviewCompleteClick() {
            completeCurrentReview();
        }

        function onReviewUndoClick() {
            undoLastCompletedReview();
        }

        function onBlockquotesReady() {
            rescan();
        }

        function onHashChange() {
            state.lastFocusedHash = "";
            state.lastFocusedStem = null;
            focusReviewHash();
        }

        if (toggleBtn) {
            toggleBtn.addEventListener("click", onToggleClick);
        }
        if (reviewPrevBtn) {
            reviewPrevBtn.addEventListener("click", onReviewPrevClick);
        }
        if (reviewCurrentBtn) {
            reviewCurrentBtn.addEventListener("click", onReviewCurrentClick);
        }
        if (reviewNextBtn) {
            reviewNextBtn.addEventListener("click", onReviewNextClick);
        }
        if (reviewCompleteBtn) {
            reviewCompleteBtn.addEventListener("click", onReviewCompleteClick);
        }
        if (reviewUndoBtn) {
            reviewUndoBtn.addEventListener("click", onReviewUndoClick);
        }
        if (reviewDoneUndoBtn) {
            reviewDoneUndoBtn.addEventListener("click", onReviewUndoClick);
        }
        if (jumpNoticeDismissBtn) {
            jumpNoticeDismissBtn.addEventListener("click", onJumpNoticeDismiss);
        }
        doc.addEventListener("myblog:blockquotes-ready", onBlockquotesReady);
        win.addEventListener("hashchange", onHashChange);

        if (canPersistReviews()) {
            var store = getReadingStore();
            if (typeof store.subscribe === "function") {
                state.unsubscribeStore = store.subscribe(siteId, function (evt) {
                    if (!evt || (evt.kind !== "reviews" && evt.kind !== "all")) return;
                    // 防同页自身写操作触发的同步重入，确保游标与单步撤销状态不被覆盖
                    if (state.isMutatingReview) return;
                    var beforeQueue = deriveReviewQueue();
                    var beforeIdx = findQuestionIndexInQueue(beforeQueue, state.reviewCursorKey);
                    loadMarkedReviewsFromStore();
                    if (state.undoSnapshot && state.markedKeys.has(state.undoSnapshot.questionKey)) {
                        state.undoSnapshot = null;
                    }
                    var afterQueue = deriveReviewQueue();
                    if (afterQueue.length > 0) {
                        state.reviewSessionCompleted = false;
                    }
                    if (state.reviewCursorKey && findQuestionIndexInQueue(afterQueue, state.reviewCursorKey) === -1) {
                        var nextTarget = pickNextCursorFromTransition(beforeQueue, beforeIdx, afterQueue);
                        state.reviewCursorKey = nextTarget ? nextTarget.questionKey : null;
                    }
                    syncAllReviewButtons();
                });
            }
        }

        // 若 blockquote-collapse 已先完成首轮扫描，立即幂等同步一次；
        // 若页面不含可折叠答案块（无 MyBlogBlockquotes），仍需检查 #review= 定位失效兜底
        if (getBlockquotesApi()) {
            rescan();
        } else {
            focusReviewHash();
        }

        function destroy() {
            if (toggleBtn) {
                toggleBtn.removeEventListener("click", onToggleClick);
            }
            if (reviewPrevBtn) {
                reviewPrevBtn.removeEventListener("click", onReviewPrevClick);
            }
            if (reviewCurrentBtn) {
                reviewCurrentBtn.removeEventListener("click", onReviewCurrentClick);
            }
            if (reviewNextBtn) {
                reviewNextBtn.removeEventListener("click", onReviewNextClick);
            }
            if (reviewCompleteBtn) {
                reviewCompleteBtn.removeEventListener("click", onReviewCompleteClick);
            }
            if (reviewUndoBtn) {
                reviewUndoBtn.removeEventListener("click", onReviewUndoClick);
            }
            if (reviewDoneUndoBtn) {
                reviewDoneUndoBtn.removeEventListener("click", onReviewUndoClick);
            }
            if (jumpNoticeDismissBtn) {
                jumpNoticeDismissBtn.removeEventListener("click", onJumpNoticeDismiss);
            }
            doc.removeEventListener("myblog:blockquotes-ready", onBlockquotesReady);
            win.removeEventListener("hashchange", onHashChange);
            if (state.unsubscribeStore) {
                state.unsubscribeStore();
                state.unsubscribeStore = null;
            }
            if (state.pulseTimer) {
                win.clearTimeout(state.pulseTimer);
                state.pulseTimer = null;
            }
            if (state.active) {
                exitStudyMode({ silent: true });
            }
        }

        return {
            rescan: rescan,
            enterStudyMode: enterStudyMode,
            exitStudyMode: exitStudyMode,
            toggleStudyMode: toggleStudyMode,
            focusReviewHash: focusReviewHash,
            getReviewQueue: deriveReviewQueue,
            getCurrentReviewQuestion: function () {
                var qList = deriveReviewQueue();
                var idx = findQuestionIndexInQueue(qList, state.reviewCursorKey);
                return idx !== -1 ? qList[idx] : (qList[0] || null);
            },
            prevReviewQuestion: prevReviewQuestion,
            nextReviewQuestion: nextReviewQuestion,
            focusCurrentReviewQuestion: focusCurrentReviewQuestion,
            completeCurrentReview: completeCurrentReview,
            undoLastCompletedReview: undoLastCompletedReview,
            hasUndoSnapshot: function () { return Boolean(state.undoSnapshot); },
            getQuestions: function () { return state.questions.slice(); },
            isActive: function () { return state.active; },
            destroy: destroy
        };
    }

    var api = {
        STRICT_ANSWER_HEADING_RE: STRICT_ANSWER_HEADING_RE,
        normalizeReviewLabel: normalizeReviewLabel,
        parseStemParagraph: parseStemParagraph,
        isCanonicalAnswerWrapper: isCanonicalAnswerWrapper,
        scanQuestions: scanQuestions,
        parseReviewHash: parseReviewHash,
        initDetailStudy: initDetailStudy
    };

    if (typeof window !== "undefined") {
        window.MyBlogDetailStudy = api;
        if (typeof document !== "undefined") {
            var autoBoot = function () {
                window.__myblogDetailStudyInstance = initDetailStudy();
            };
            if (document.readyState === "loading") {
                document.addEventListener("DOMContentLoaded", autoBoot);
            } else {
                autoBoot();
            }
        }
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
})(typeof window !== "undefined" ? window : globalThis);
