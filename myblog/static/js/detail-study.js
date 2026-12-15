/**
 * 详情页轻量学习模式控制器 (detail-study.js)
 * 1. 仅扫描 [data-detail-shell] #article-start [data-cb-block="markdown"] .cb-markdown-body；
 * 2. 严格识别规范 **习题** N / **例题** N 与阅读材料小题（**阅读材料** + **（1）**），
 *    并与通过 window.MyBlogBlockquotes 暴露的规范答案折叠块一一配对，
 *    显式排除技术文章中的「思路 / 推导 / 证明」与无题干孤立引用，确保 0 误判；
 * 3. 生成稳定题目标识 q1:<block_key>:<question_ordinal>:<subquestion_ordinal>（优先 data-cb-block-id）；
 * 4. 进入学习模式前快照每道答案展开状态并收起未由 URL hash 指定的答案，退出时 100% 还原并保留已存复习标记；
 * 5. 支持 auto/manual 站点默认策略（auto 仅首次初始化触发一次）、#review=<key> 定位题干不展开答案、
 *    复用 window.MyBlogReadingStore 持久化复习标记、版本隔离与跨标签页同步。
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

    var STAR_ICON_SVG =
        '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
        'stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="ui-icon">' +
        '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>' +
        "</svg>";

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

    function parseStemParagraph(el) {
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
                return {
                    kind: "question",
                    labelType: fullMatch[1],
                    number: fullMatch[2],
                    displayLabel: fullMatch[1] + " " + fullMatch[2]
                };
            }
            return null;
        }

        var strongQuestionMatch = strongText.match(QUESTION_FULL_RE);
        if (strongQuestionMatch) {
            return {
                kind: "question",
                labelType: strongQuestionMatch[1],
                number: strongQuestionMatch[2],
                displayLabel: strongQuestionMatch[1] + " " + strongQuestionMatch[2]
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
                displayLabel: "小题 (" + subMatch[1] + ")"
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

    function scanQuestions(shellEl, blockquotesApi) {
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
                            activeGroup = { kind: "question", ordinal: groupOrdinal, subCount: 0 };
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
                        results.push({
                            questionKey: questionKey,
                            blockKey: blockKey,
                            questionOrdinal: activeGroup.ordinal,
                            subquestionOrdinal: subOrdinal,
                            label: pendingStem.displayLabel,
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

                var stemInfo = parseStemParagraph(child);
                if (stemInfo) {
                    if (stemInfo.kind === "question") {
                        activeGroup = { kind: "question", ordinal: null, subCount: 0 };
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
                            activeGroup = { kind: "material", ordinal: null, subCount: 0 };
                        }
                        pendingStem = null;
                        continue;
                    }
                    if (stemInfo.kind === "subquestion") {
                        if (activeGroup) {
                            pendingStem = {
                                el: child,
                                nodes: [child],
                                isSub: true,
                                displayLabel: stemInfo.displayLabel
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
        var encoded = hashStr.slice("#review=".length);
        if (!encoded) return null;
        try {
            return decodeURIComponent(encoded);
        } catch (_err) {
            return encoded;
        }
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

        var state = {
            active: false,
            questions: [],
            questionByKey: new Map(),
            preStudyExpanded: new Map(),
            actionBars: new Map(),
            markedKeys: new Set(),
            hasHandledAutoEnter: false,
            userExited: false,
            storageError: "",
            statusMessage: "",
            unsubscribeStore: null,
            pulseTimer: null
        };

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
                state.markedKeys.add(res.items[i].question_key);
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

        function syncToolbarUi() {
            var total = state.questions.length;
            if (total === 0) {
                toolbar.hidden = true;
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
            if (!canPersistReviews()) {
                var reason = readingEnabled ? "storage_unavailable" : "reading_disabled";
                setStatus(getErrorNotice(reason), true);
                return;
            }
            var store = getReadingStore();
            var currentlyMarked = state.markedKeys.has(q.questionKey);
            var res = currentlyMarked
                ? store.removeReview(siteId, {
                    page_id: pageId,
                    revision_id: revisionId,
                    question_key: q.questionKey
                })
                : store.addReview(siteId, {
                    page_id: pageId,
                    revision_id: revisionId,
                    question_key: q.questionKey
                });

            if (!res.ok) {
                state.storageError = res.reason || "storage_unavailable";
                setStatus(getErrorNotice(state.storageError), true);
                syncReviewButtonState(q, btn);
                syncToolbarUi();
                return;
            }

            state.storageError = "";
            if (currentlyMarked) {
                state.markedKeys.delete(q.questionKey);
                setStatus("已取消「" + q.label + "」的复习标记。", false);
            } else {
                state.markedKeys.add(q.questionKey);
                setStatus("已将「" + q.label + "」标记为待复习。", false);
            }
            syncReviewButtonState(q, btn);
            syncToolbarUi();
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
            btn.innerHTML = STAR_ICON_SVG + '<span data-study-review-label>标记复习</span>';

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
            var key = parseReviewHash(hash);
            if (!key) return false;
            var q = state.questionByKey.get(key);
            if (!q || !q.stemEl) return false;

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
                stem.classList.remove("detail-study-review-target");
                stem.classList.add("detail-study-review-target");
                if (state.pulseTimer) {
                    win.clearTimeout(state.pulseTimer);
                }
                state.pulseTimer = win.setTimeout(function () {
                    if (stem.classList) {
                        stem.classList.remove("detail-study-review-target");
                    }
                    state.pulseTimer = null;
                }, 1600);
            }
            // 明确仅定位题干，绝不自动展开对应答案折叠块
            return true;
        }

        function rescan() {
            var bqApi = getBlockquotesApi();
            if (!bqApi) return [];

            var found = scanQuestions(shell, bqApi);
            state.questions = found;
            state.questionByKey.clear();
            for (var i = 0; i < found.length; i++) {
                var q = found[i];
                state.questionByKey.set(q.questionKey, q);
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

        function onBlockquotesReady() {
            rescan();
        }

        function onHashChange() {
            focusReviewHash();
        }

        if (toggleBtn) {
            toggleBtn.addEventListener("click", onToggleClick);
        }
        doc.addEventListener("myblog:blockquotes-ready", onBlockquotesReady);
        win.addEventListener("hashchange", onHashChange);

        if (canPersistReviews()) {
            var store = getReadingStore();
            if (typeof store.subscribe === "function") {
                state.unsubscribeStore = store.subscribe(siteId, function (evt) {
                    if (!evt || (evt.kind !== "reviews" && evt.kind !== "all")) return;
                    loadMarkedReviewsFromStore();
                    syncAllReviewButtons();
                });
            }
        }

        // 若 blockquote-collapse 已先完成首轮扫描，立即幂等同步一次
        if (getBlockquotesApi()) {
            rescan();
        }

        function destroy() {
            if (toggleBtn) {
                toggleBtn.removeEventListener("click", onToggleClick);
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
            getQuestions: function () { return state.questions.slice(); },
            isActive: function () { return state.active; },
            destroy: destroy
        };
    }

    var api = {
        STRICT_ANSWER_HEADING_RE: STRICT_ANSWER_HEADING_RE,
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
