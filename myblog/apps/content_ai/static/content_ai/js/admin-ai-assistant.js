/**
 * Wagtail 8.1 页面编辑页全站 AI 创作助手抽屉 (admin-ai-assistant.js)
 *
 * 严格约束：
 * 1. 无侵入注入：仅当 URL 命中页面编辑/新建页且 bootstrap 返回 supported=true 时注入入口按钮；
 * 2. 严格从编辑器当前实时积木（body）采样纯文本，绝不读取旧 intro，绝不回读数据库；
 * 3. 严禁使用字符串 HTML 拼接渲染任何 AI 返回文本，全部采用 createElement + textContent 防 XSS；
 * 4. 采纳回填仅修改当前前端表单控件（含回填前内存快照与一键撤销），绝不自动保存或发布。
 */
(function (window, document) {
    "use strict";

    var UPLOAD_TOKEN_RE = /<!--cb-vditor-upload:[A-Za-z0-9]+-->/g;
    var REAL_BLOCK_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
    // UX-21：学习材料发布前专项体检的 4 类确定性 category（与后端 structure_check 契约保持一致）
    var STUDY_ISSUE_CATEGORIES = {
        study_missing_answer: true,
        study_answer_first_line: true,
        study_question_heading: true,
        study_material_pairing: true
    };
    var STRUCTURE_FIELD_LABELS = {
        body: "正文",
        title: "标题",
        intro: "简介",
        summary: "摘要",
        tags: "标签",
        featured_image: "封面图",
        cover_image: "封面图",
        topic: "主题分类",
        repo_url: "仓库地址",
        search_description: "搜索描述"
    };
    var RICH_TEXT_KEYS = {
        rich_text: true,
        richtext: true,
        paragraph: true,
        content: true,
        prerequisites: true,
        overview: true,
        answer: true,
        body: true
    };

    function getConfig() {
        return window.CONTENT_AI_EDITOR_CONFIG || {};
    }

    function getCsrfToken() {
        var form = document.getElementById("page-edit-form") || document.querySelector("form[data-edit-form]");
        var inp = (form && form.querySelector('input[name="csrfmiddlewaretoken"]')) ||
            document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (inp && inp.value) return inp.value;
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    function parseEditorRoute(pathname) {
        var path = String(pathname || window.location.pathname || "");
        var editMatch = path.match(/(?:^|\/)pages\/(\d+)\/edit\/?$/);
        if (editMatch) {
            return {
                mode: "edit",
                pageId: parseInt(editMatch[1], 10)
            };
        }
        var addMatch = path.match(/(?:^|\/)pages\/add\/([a-zA-Z0-9_]+)\/([a-zA-Z0-9_]+)\/(\d+)\/?$/);
        if (addMatch) {
            return {
                mode: "create",
                appLabel: addMatch[1],
                model: addMatch[2],
                parentId: parseInt(addMatch[3], 10)
            };
        }
        return null;
    }

    function createSparkIcon() {
        var ns = "http://www.w3.org/2000/svg";
        var svg = document.createElementNS(ns, "svg");
        svg.setAttribute("width", "16");
        svg.setAttribute("height", "16");
        svg.setAttribute("viewBox", "0 0 20 20");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.6");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", "cai-icon");

        var p1 = document.createElementNS(ns, "path");
        p1.setAttribute("d", "M10 2.5L11.7 7.3L16.5 9L11.7 10.7L10 15.5L8.3 10.7L3.5 9L8.3 7.3Z");
        var p2 = document.createElementNS(ns, "path");
        p2.setAttribute("d", "M15.5 3.5V6.5M14 5H17");
        svg.appendChild(p1);
        svg.appendChild(p2);
        return svg;
    }

    function normalizeAnalyticsOperationsUrl(rawUrl) {
        var value = String(rawUrl || "").trim();
        // Bootstrap supplies a Django-generated same-origin path. Reject
        // absolute/protocol-relative URLs so this shortcut cannot become an
        // open redirect if the payload is ever malformed.
        if (!value || value.charAt(0) !== "/" || value.indexOf("//") === 0) return "";
        if (/[\\<>"'`\s]/.test(value)) return "";
        return value;
    }

    function createWorkbenchQuickEntry(doc, rawUrl) {
        var url = normalizeAnalyticsOperationsUrl(rawUrl);
        if (!url || !doc || typeof doc.createElement !== "function") return null;

        var section = doc.createElement("section");
        section.className = "cai-drawer-section cai-workbench-section";
        section.setAttribute("data-cai-workbench", "1");

        var heading = doc.createElement("div");
        heading.className = "cai-field-label-row";
        var title = doc.createElement("h3");
        title.className = "cai-issue-title";
        title.textContent = "工作台 / 快捷入口";
        heading.appendChild(title);
        section.appendChild(heading);

        var note = doc.createElement("p");
        note.className = "cai-note cai-note--block";
        note.textContent = "从这里查看内容维护、审核和数据分析总览。";
        section.appendChild(note);

        var actions = doc.createElement("div");
        actions.className = "cai-button-row";
        var link = doc.createElement("a");
        link.className = "button button-small button-secondary";
        link.setAttribute("href", url);
        link.setAttribute("target", "_blank");
        link.setAttribute("rel", "noopener noreferrer");
        link.setAttribute("aria-label", "打开运营总览（新标签页）");
        link.textContent = "打开运营总览";
        actions.appendChild(link);
        section.appendChild(actions);
        return section;
    }

    function draftailJsonToText(rawValue) {
        if (rawValue === null || rawValue === undefined) return "";
        if (typeof rawValue !== "string") return String(rawValue);
        var trimmed = rawValue.trim();
        if (!trimmed) return "";
        if (trimmed.charAt(0) === "{") {
            try {
                var parsed = JSON.parse(trimmed);
                if (parsed && Array.isArray(parsed.blocks)) {
                    var lines = [];
                    parsed.blocks.forEach(function (blk) {
                        if (!blk) return;
                        var txt = String(blk.text || "").trim();
                        if (!txt) return;
                        var btype = String(blk.type || "unstyled");
                        if (btype === "header-one") lines.push("# " + txt);
                        else if (btype === "header-two") lines.push("## " + txt);
                        else if (btype === "header-three") lines.push("### " + txt);
                        else if (btype === "header-four") lines.push("#### " + txt);
                        else if (btype === "unordered-list-item") lines.push("- " + txt);
                        else if (btype === "ordered-list-item") lines.push("1. " + txt);
                        else if (btype === "blockquote") lines.push("> " + txt);
                        else lines.push(txt);
                    });
                    return lines.join("\n");
                }
            } catch (_e) {
                // 非 JSON 时按普通字符串继续处理
            }
        }
        return trimmed;
    }

    function sanitizeCollectedBlockValue(blockType, rawValue) {
        var btype = String(blockType || "").toLowerCase();
        if (btype === "interactive_html") {
            if (rawValue && typeof rawValue === "object" && !Array.isArray(rawValue)) {
                return {
                    title: String(rawValue.title || "").replace(UPLOAD_TOKEN_RE, ""),
                    caption: String(rawValue.caption || "").replace(UPLOAD_TOKEN_RE, "")
                };
            }
            return { title: "", caption: "" };
        }
        if (btype === "markdown" || btype === "markdown_block" || btype === "md") {
            return String(rawValue || "").replace(UPLOAD_TOKEN_RE, "");
        }
        if (btype === "rich_text" || btype === "richtext" || btype === "paragraph") {
            return draftailJsonToText(rawValue);
        }
        if (rawValue && typeof rawValue === "object" && !Array.isArray(rawValue)) {
            var out = {};
            Object.keys(rawValue).forEach(function (k) {
                var lk = String(k || "").toLowerCase();
                if (lk === "html_source" || lk === "raw_html" || lk === "html_document") {
                    return;
                }
                var v = rawValue[k];
                if (RICH_TEXT_KEYS[k] && typeof v === "string") {
                    out[k] = draftailJsonToText(v);
                } else if (typeof v === "string") {
                    out[k] = v.replace(UPLOAD_TOKEN_RE, "");
                } else {
                    out[k] = v;
                }
            });
            return out;
        }
        return rawValue;
    }

    /**
     * 剥离 StreamField 中的重型运行时源码载荷（如 interactive_html 的 html_source），
     * 仅保留语义标题与静态说明发往后端 AI 接口，避免多 3D 交互文章触发请求体上限。
     */
    function stripHeavyRuntimePayloads(blocks) {
        if (!Array.isArray(blocks)) return [];
        return blocks.map(function (blk) {
            if (!blk || typeof blk !== "object") return blk;
            var btype = String(blk.type || "").toLowerCase();
            function attachMeta(outObj) {
                if (Object.prototype.hasOwnProperty.call(blk, "field")) outObj.field = blk.field;
                if (Object.prototype.hasOwnProperty.call(blk, "id")) outObj.id = blk.id;
                if (Object.prototype.hasOwnProperty.call(blk, "index")) outObj.index = blk.index;
                return outObj;
            }
            if (btype === "interactive_html") {
                var rawVal = blk.value;
                if (rawVal && typeof rawVal === "object" && !Array.isArray(rawVal)) {
                    return attachMeta({
                        type: blk.type,
                        value: {
                            title: String(rawVal.title || "").replace(UPLOAD_TOKEN_RE, ""),
                            caption: String(rawVal.caption || "").replace(UPLOAD_TOKEN_RE, "")
                        }
                    });
                }
                return attachMeta({
                    type: blk.type,
                    value: { title: "", caption: "" }
                });
            }
            if (blk.value && typeof blk.value === "object" && !Array.isArray(blk.value)) {
                var cleaned = {};
                Object.keys(blk.value).forEach(function (k) {
                    var lk = String(k || "").toLowerCase();
                    if (lk === "html_source" || lk === "raw_html" || lk === "html_document") {
                        return;
                    }
                    cleaned[k] = blk.value[k];
                });
                return attachMeta({
                    type: blk.type,
                    value: cleaned
                });
            }
            return blk;
        });
    }

    function normalizeRealBlockId(rawId) {
        if (typeof rawId !== "string") return null;
        var trimmed = rawId.trim();
        if (!REAL_BLOCK_UUID_RE.test(trimmed)) return null;
        return trimmed.toLowerCase();
    }

    function isStudyCheckCategory(category) {
        var key = String(category || "").trim();
        return Boolean(key && STUDY_ISSUE_CATEGORIES[key]);
    }

    function isStudyCheckIssue(issue) {
        if (!issue || typeof issue !== "object") return false;
        if (String(issue.severity || "") === "pass") return false;
        return isStudyCheckCategory(issue.category);
    }

    function isValidStructureTarget(target) {
        if (!target || typeof target !== "object") return false;
        var kind = String(target.kind || "").trim();
        var fieldName = String(target.field || "").trim();
        if (!fieldName) return false;
        if (kind === "field") return true;
        if (kind === "block" || kind === "snippet") {
            var hasRealId = Boolean(normalizeRealBlockId(target.block_id));
            var hasValidIdx = typeof target.block_index === "number" && isFinite(target.block_index) && target.block_index >= 0;
            return hasRealId || hasValidIdx;
        }
        return false;
    }

    function getLocateButtonLabel(kind, isStudy) {
        if (isStudy) return "定位问题";
        if (kind === "field") return "定位字段";
        if (kind === "block") return "定位积木";
        if (kind === "snippet") return "定位首处问题";
        return "定位";
    }

    function partitionStructureCheckIssues(issues) {
        var list = Array.isArray(issues) ? issues : [];
        var studyWarn = [];
        var studySugg = [];
        var generalWarn = [];
        var generalSugg = [];
        var passItems = [];

        list.forEach(function (item) {
            if (!item || typeof item !== "object") return;
            var sev = String(item.severity || "suggestion");
            if (sev === "pass") {
                passItems.push(item);
                return;
            }
            if (isStudyCheckCategory(item.category)) {
                if (sev === "warning") studyWarn.push(item);
                else studySugg.push(item);
            } else {
                if (sev === "warning") generalWarn.push(item);
                else generalSugg.push(item);
            }
        });

        var studyIssues = studyWarn.concat(studySugg);
        var generalIssues = generalWarn.concat(generalSugg);
        return {
            studyIssues: studyIssues,
            generalIssues: generalIssues,
            passItems: passItems,
            activeCount: studyIssues.length + generalIssues.length
        };
    }

    function formatStructureIssueLocation(issue, fieldLabels) {
        if (!issue || typeof issue !== "object") return "";
        if (String(issue.severity || "") === "pass") return "";
        var target = issue.target;
        if (!isValidStructureTarget(target)) return "";
        var kind = String(target.kind || "").trim();
        var fieldName = String(target.field || "").trim();
        var labelMap = fieldLabels && typeof fieldLabels === "object" ? fieldLabels : null;
        var fieldLabel = (labelMap && labelMap[fieldName]) || STRUCTURE_FIELD_LABELS[fieldName] || fieldName || "正文";
        if (kind === "field") {
            return fieldLabel;
        }
        var parts = [fieldLabel];
        if (typeof target.block_index === "number" && isFinite(target.block_index) && target.block_index >= 0) {
            parts.push("第 " + (Math.floor(target.block_index) + 1) + " 个积木");
        }
        if (typeof target.line === "number" && isFinite(target.line) && target.line >= 1) {
            parts.push("第 " + Math.floor(target.line) + " 行");
        }
        return parts.join(" · ");
    }

    function createStructureSvgIcon(doc, iconName, extraClass) {
        var ns = "http://www.w3.org/2000/svg";
        var svg = doc.createElementNS(ns, "svg");
        svg.setAttribute("width", "14");
        svg.setAttribute("height", "14");
        svg.setAttribute("viewBox", "0 0 16 16");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.6");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", extraClass ? ("cai-inline-icon " + extraClass) : "cai-inline-icon");

        function addPath(d) {
            var p = doc.createElementNS(ns, "path");
            p.setAttribute("d", d);
            svg.appendChild(p);
        }

        function addCircle(cx, cy, r) {
            var c = doc.createElementNS(ns, "circle");
            c.setAttribute("cx", String(cx));
            c.setAttribute("cy", String(cy));
            c.setAttribute("r", String(r));
            svg.appendChild(c);
        }

        if (iconName === "chevron-right") {
            addPath("M6 3.5L10.5 8L6 12.5");
        } else if (iconName === "book") {
            addPath("M2.5 3.5h4a1.8 1.8 0 0 1 1.5.8V13a1.5 1.5 0 0 0-1.5-.5h-4z");
            addPath("M13.5 3.5h-4a1.8 1.8 0 0 0-1.5.8V13a1.5 1.5 0 0 1 1.5-.5h4z");
        } else if (iconName === "pin") {
            addPath("M8 14s4.5-3.8 4.5-7.5a4.5 4.5 0 1 0-9 0C3.5 10.2 8 14 8 14z");
            addCircle(8, 6.5, 1.5);
        } else if (iconName === "target") {
            addCircle(8, 8, 4.5);
            addPath("M8 1.5v2M8 12.5v2M1.5 8h2M12.5 8h2");
            addCircle(8, 8, 1.2);
        } else if (iconName === "warning") {
            addPath("M8 2.2L14.2 13H1.8L8 2.2z");
            addPath("M8 6.2v3.3");
            addPath("M8 11.4h.01");
        } else if (iconName === "info") {
            addCircle(8, 8, 6);
            addPath("M8 7.4v3.6");
            addPath("M8 5.1h.01");
        } else if (iconName === "check") {
            addPath("M3.5 8.2L6.6 11.3L12.8 4.8");
        }
        return svg;
    }

    function createStructureCheckRenderer(options) {
        var opts = options && typeof options === "object" ? options : {};
        var doc = opts.doc || document;
        var resultsBox = opts.resultsBox;
        var isStaleFn = typeof opts.isStale === "function" ? opts.isStale : function () { return false; };
        var onLocate = typeof opts.onLocate === "function" ? opts.onLocate : function () {};
        var onBeforeRender = typeof opts.onBeforeRender === "function" ? opts.onBeforeRender : null;
        var fieldLabels = opts.fieldLabels && typeof opts.fieldLabels === "object" ? opts.fieldLabels : null;

        var currentFilter = "all";
        var refs = {
            filterRow: null,
            allBtn: null,
            studyBtn: null,
            studyDetails: null,
            generalSection: null,
            passDetails: null
        };

        function emptyNode(el) {
            while (el && el.firstChild) {
                el.removeChild(el.firstChild);
            }
        }

        function createIssueCard(issue) {
            var sev = String((issue && issue.severity) || "suggestion");
            var isStudy = isStudyCheckIssue(issue);
            var card = doc.createElement("article");
            card.className = "cai-issue-card cai-issue-card--" + sev;
            card.setAttribute("data-cai-issue-category", String((issue && issue.category) || ""));
            card.setAttribute("data-cai-issue-severity", sev);

            var head = doc.createElement("div");
            head.className = "cai-issue-head";
            var titleEl = doc.createElement("h4");
            titleEl.className = "cai-issue-title";
            titleEl.textContent = String((issue && issue.title) || "");

            var badge = doc.createElement("span");
            badge.className = "cai-badge " + (
                sev === "warning" ? "cai-badge--warn" : (sev === "pass" ? "cai-badge--ok" : "cai-badge--info")
            );
            badge.appendChild(createStructureSvgIcon(
                doc,
                sev === "warning" ? "warning" : (sev === "pass" ? "check" : "info")
            ));
            badge.appendChild(doc.createTextNode(
                sev === "warning" ? "需关注" : (sev === "pass" ? "已通过" : "优化建议")
            ));
            head.appendChild(titleEl);
            head.appendChild(badge);
            card.appendChild(head);

            var locationText = formatStructureIssueLocation(issue, fieldLabels);
            if (locationText) {
                var locRow = doc.createElement("div");
                locRow.className = "cai-issue-location";
                locRow.setAttribute("data-cai-issue-location", "1");
                locRow.appendChild(createStructureSvgIcon(doc, "pin"));
                var locTextEl = doc.createElement("span");
                locTextEl.textContent = locationText;
                locRow.appendChild(locTextEl);
                card.appendChild(locRow);
            }

            if (issue && issue.detail) {
                var detailEl = doc.createElement("p");
                detailEl.className = "cai-issue-detail";
                detailEl.textContent = String(issue.detail);
                card.appendChild(detailEl);
            }

            if (sev !== "pass" && issue && isValidStructureTarget(issue.target)) {
                var actionsRow = doc.createElement("div");
                actionsRow.className = "cai-issue-actions";
                var locateBtn = doc.createElement("button");
                locateBtn.type = "button";
                locateBtn.className = "cai-locate-btn";
                var btnLabel = getLocateButtonLabel(String(issue.target.kind || ""), isStudy);
                locateBtn.appendChild(createStructureSvgIcon(doc, "target"));
                locateBtn.appendChild(doc.createTextNode(btnLabel));
                locateBtn.setAttribute(
                    "aria-label",
                    btnLabel + "：" + String(issue.title || "") + (locationText ? ("（" + locationText + "）") : "")
                );
                locateBtn.disabled = Boolean(isStaleFn());
                locateBtn.addEventListener("click", function () {
                    onLocate(issue);
                });
                actionsRow.appendChild(locateBtn);
                card.appendChild(actionsRow);
            }
            return card;
        }

        function setFilter(nextFilter) {
            var normalized = nextFilter === "study" && refs.studyDetails ? "study" : "all";
            currentFilter = normalized;

            if (refs.allBtn) {
                refs.allBtn.className = "cai-segmented-btn" + (normalized === "all" ? " is-active" : "");
                refs.allBtn.setAttribute("aria-pressed", normalized === "all" ? "true" : "false");
            }
            if (refs.studyBtn) {
                refs.studyBtn.className = "cai-segmented-btn" + (normalized === "study" ? " is-active" : "");
                refs.studyBtn.setAttribute("aria-pressed", normalized === "study" ? "true" : "false");
            }
            if (refs.studyDetails) {
                refs.studyDetails.hidden = false;
                if (normalized === "study") {
                    refs.studyDetails.open = true;
                }
            }
            if (refs.generalSection) {
                refs.generalSection.hidden = normalized === "study";
            }
            if (refs.passDetails) {
                refs.passDetails.hidden = normalized === "study";
            }
        }

        function syncLocateButtonsDisabled(disabled) {
            if (!resultsBox || typeof resultsBox.querySelectorAll !== "function") return;
            var btns = resultsBox.querySelectorAll(".cai-locate-btn");
            for (var i = 0; i < btns.length; i += 1) {
                btns[i].disabled = Boolean(disabled);
            }
        }

        function render(data) {
            var payload = data && typeof data === "object" ? data : {};
            emptyNode(resultsBox);
            currentFilter = "all";
            refs = {
                filterRow: null,
                allBtn: null,
                studyBtn: null,
                studyDetails: null,
                generalSection: null,
                passDetails: null
            };

            if (onBeforeRender) {
                onBeforeRender(resultsBox, payload);
            }

            var stats = payload.stats || {};
            // summary_counts 直接消费后端统一汇总，绝不在前端对学习专项问题做二次加总
            var counts = payload.summary_counts || {};
            var statsGrid = doc.createElement("div");
            statsGrid.className = "cai-stats-grid";
            [
                { key: "plain_text_chars", label: "有效字数", value: stats.plain_text_chars != null ? stats.plain_text_chars : 0, mod: "" },
                { key: "block_count", label: "积木数", value: stats.block_count != null ? stats.block_count : 0, mod: "" },
                { key: "heading_count", label: "标题数", value: stats.heading_count != null ? stats.heading_count : 0, mod: "" },
                { key: "warning", label: "需关注", value: counts.warning != null ? counts.warning : 0, mod: "cai-stat-tile--warn" },
                { key: "suggestion", label: "优化建议", value: counts.suggestion != null ? counts.suggestion : 0, mod: "cai-stat-tile--info" },
                { key: "pass", label: "已通过", value: counts.pass != null ? counts.pass : 0, mod: "cai-stat-tile--ok" }
            ].forEach(function (item) {
                var tile = doc.createElement("div");
                tile.className = item.mod ? ("cai-stat-tile " + item.mod) : "cai-stat-tile";
                tile.setAttribute("data-cai-stat-key", item.key);
                var val = doc.createElement("div");
                val.className = "cai-stat-value";
                val.textContent = String(item.value);
                var lbl = doc.createElement("div");
                lbl.className = "cai-stat-label";
                lbl.textContent = item.label;
                tile.appendChild(val);
                tile.appendChild(lbl);
                statsGrid.appendChild(tile);
            });
            resultsBox.appendChild(statsGrid);

            var partitioned = partitionStructureCheckIssues(payload.issues);
            var studyIssues = partitioned.studyIssues;
            var generalIssues = partitioned.generalIssues;
            var passItems = partitioned.passItems;
            var hasStudyIssues = studyIssues.length > 0;

            // 仅当存在学习材料专项问题时渲染筛选切换条与可折叠学习分组；普通文章保持 UX-08 简洁面板
            if (hasStudyIssues) {
                var filterRow = doc.createElement("div");
                filterRow.className = "cai-filter-row";
                filterRow.setAttribute("data-cai-study-filter", "1");

                var seg = doc.createElement("div");
                seg.className = "cai-segmented";
                seg.setAttribute("role", "group");
                seg.setAttribute("aria-label", "筛选体检问题");

                var allBtn = doc.createElement("button");
                allBtn.type = "button";
                allBtn.className = "cai-segmented-btn is-active";
                allBtn.setAttribute("data-cai-filter-value", "all");
                allBtn.setAttribute("aria-pressed", "true");
                allBtn.textContent = "全部问题 " + partitioned.activeCount;
                allBtn.addEventListener("click", function () {
                    setFilter("all");
                });

                var studyBtn = doc.createElement("button");
                studyBtn.type = "button";
                studyBtn.className = "cai-segmented-btn";
                studyBtn.setAttribute("data-cai-filter-value", "study");
                studyBtn.setAttribute("aria-pressed", "false");
                studyBtn.textContent = "学习材料 " + studyIssues.length;
                studyBtn.addEventListener("click", function () {
                    setFilter("study");
                });

                seg.addEventListener("keydown", function (ev) {
                    var key = ev && ev.key;
                    if (key !== "ArrowLeft" && key !== "ArrowRight") return;
                    if (ev.target === allBtn && typeof studyBtn.focus === "function") {
                        ev.preventDefault();
                        studyBtn.focus();
                    } else if (ev.target === studyBtn && typeof allBtn.focus === "function") {
                        ev.preventDefault();
                        allBtn.focus();
                    }
                });

                seg.appendChild(allBtn);
                seg.appendChild(studyBtn);
                filterRow.appendChild(seg);
                resultsBox.appendChild(filterRow);

                refs.filterRow = filterRow;
                refs.allBtn = allBtn;
                refs.studyBtn = studyBtn;

                var studyDetails = doc.createElement("details");
                studyDetails.className = "cai-group-details cai-study-details";
                studyDetails.setAttribute("data-cai-study-group", "1");
                studyDetails.open = true;

                var studySummary = doc.createElement("summary");
                studySummary.className = "cai-summary-trigger";

                var studySummaryLeft = doc.createElement("span");
                studySummaryLeft.className = "cai-summary-left";
                studySummaryLeft.appendChild(createStructureSvgIcon(doc, "chevron-right", "cai-summary-chevron"));
                studySummaryLeft.appendChild(createStructureSvgIcon(doc, "book"));
                studySummaryLeft.appendChild(doc.createTextNode("学习材料检查"));

                var studyCountEl = doc.createElement("span");
                studyCountEl.className = "cai-group-count";
                studyCountEl.textContent = studyIssues.length + " 项";

                studySummary.appendChild(studySummaryLeft);
                studySummary.appendChild(studyCountEl);
                studyDetails.appendChild(studySummary);

                var studyGroup = doc.createElement("div");
                studyGroup.className = "cai-issue-group";
                studyIssues.forEach(function (it) {
                    studyGroup.appendChild(createIssueCard(it));
                });
                studyDetails.appendChild(studyGroup);
                resultsBox.appendChild(studyDetails);
                refs.studyDetails = studyDetails;
            }

            if (generalIssues.length > 0) {
                var generalSection = doc.createElement("div");
                generalSection.className = "cai-general-section";
                generalSection.setAttribute("data-cai-general-group", "1");

                if (hasStudyIssues) {
                    var genHeading = doc.createElement("div");
                    genHeading.className = "cai-section-heading";
                    var genTitle = doc.createElement("span");
                    genTitle.textContent = "常规检查项";
                    var genCount = doc.createElement("span");
                    genCount.className = "cai-group-count";
                    genCount.textContent = generalIssues.length + " 项";
                    genHeading.appendChild(genTitle);
                    genHeading.appendChild(genCount);
                    generalSection.appendChild(genHeading);
                }

                var generalGroup = doc.createElement("div");
                generalGroup.className = "cai-issue-group";
                generalIssues.forEach(function (it) {
                    generalGroup.appendChild(createIssueCard(it));
                });
                generalSection.appendChild(generalGroup);
                resultsBox.appendChild(generalSection);
                refs.generalSection = generalSection;
            }

            if (passItems.length > 0) {
                var passDetails = doc.createElement("details");
                passDetails.className = "cai-pass-details cai-group-details";
                passDetails.setAttribute("data-cai-pass-group", "1");
                passDetails.open = false;

                var passSummary = doc.createElement("summary");
                passSummary.className = "cai-pass-summary cai-summary-trigger";

                var passSummaryLeft = doc.createElement("span");
                passSummaryLeft.className = "cai-summary-left";
                passSummaryLeft.appendChild(createStructureSvgIcon(doc, "chevron-right", "cai-summary-chevron"));
                passSummaryLeft.appendChild(createStructureSvgIcon(doc, "check"));
                passSummaryLeft.appendChild(doc.createTextNode("已通过检查项"));

                var passCountEl = doc.createElement("span");
                passCountEl.className = "cai-group-count";
                passCountEl.textContent = passItems.length + " 项";

                passSummary.appendChild(passSummaryLeft);
                passSummary.appendChild(passCountEl);
                passDetails.appendChild(passSummary);

                var passGroup = doc.createElement("div");
                passGroup.className = "cai-issue-group";
                passItems.forEach(function (it) {
                    passGroup.appendChild(createIssueCard(it));
                });
                passDetails.appendChild(passGroup);
                resultsBox.appendChild(passDetails);
                refs.passDetails = passDetails;
            }

            var disclaimer = doc.createElement("p");
            disclaimer.className = "cai-note cai-check-disclaimer";
            disclaimer.textContent = "体检仅作参考，不阻断发布。";
            resultsBox.appendChild(disclaimer);
        }

        return {
            createIssueCard: createIssueCard,
            render: render,
            setFilter: setFilter,
            getFilter: function () { return currentFilter; },
            syncLocateButtonsDisabled: syncLocateButtonsDisabled
        };
    }

    function cssAttrEscape(val) {
        return String(val == null ? "" : val).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
    }

    function readLiveDraftailValue(inputEl) {
        if (!inputEl) return "";
        if (inputEl.draftailEditor && typeof inputEl.draftailEditor.getEditorState === "function") {
            try {
                var editorState = inputEl.draftailEditor.getEditorState();
                var contentState = editorState && typeof editorState.getCurrentContent === "function"
                    ? editorState.getCurrentContent()
                    : null;
                if (contentState) {
                    if (window.DraftJS && typeof window.DraftJS.convertToRaw === "function") {
                        return JSON.stringify(window.DraftJS.convertToRaw(contentState));
                    }
                    if (typeof contentState.getBlocksAsArray === "function") {
                        var rawBlocks = contentState.getBlocksAsArray().map(function (blk) {
                            return {
                                type: typeof blk.getType === "function" ? blk.getType() : "unstyled",
                                text: typeof blk.getText === "function" ? blk.getText() : ""
                            };
                        });
                        return JSON.stringify({ blocks: rawBlocks });
                    }
                }
            } catch (_e) {
                // Draftail 实时状态读取异常时回退到隐藏输入框
            }
        }
        return inputEl.value !== undefined && inputEl.value !== null ? String(inputEl.value) : "";
    }

    function findDraftailInputInScope(scopeEl, preferredSuffix) {
        if (!scopeEl || typeof scopeEl.querySelectorAll !== "function") return null;
        var candidates = scopeEl.querySelectorAll("input, textarea");
        var fallback = null;
        for (var i = 0; i < candidates.length; i += 1) {
            var el = candidates[i];
            if (!el.draftailEditor || typeof el.draftailEditor.getEditorState !== "function") continue;
            if (preferredSuffix) {
                var nm = String(el.name || "");
                if (nm === preferredSuffix || nm.endsWith("-" + preferredSuffix)) {
                    return el;
                }
            }
            if (!fallback) fallback = el;
        }
        return preferredSuffix ? null : fallback;
    }

    function isStreamChildDeleted(child) {
        if (!child) return true;
        if (child.deleted === true) return true;
        if (child.deletedInput && String(child.deletedInput.value || "") === "1") return true;
        if (child.prefix) {
            var delEl = document.querySelector('input[name="' + cssAttrEscape(child.prefix) + '-deleted"]');
            if (delEl && String(delEl.value || "") === "1") return true;
        }
        if (child.element && child.element.getAttribute("aria-hidden") === "true" && child.element.classList.contains("c-sf-container__block-container--deleted")) {
            return true;
        }
        return false;
    }

    function extractStructureBlockRawValue(child, btype) {
        var rawVal = null;
        var wrappedId = null;
        // Wagtail 8.1.1：StreamChild.getValue() 返回 {type, value, id} 包装对象，
        // child.block.getValue() 才是实际积木值。
        if (child.block && typeof child.block.getValue === "function") {
            rawVal = child.block.getValue();
        } else if (typeof child.getValue === "function") {
            var got = child.getValue();
            if (
                got &&
                typeof got === "object" &&
                !Array.isArray(got) &&
                Object.prototype.hasOwnProperty.call(got, "type") &&
                Object.prototype.hasOwnProperty.call(got, "value")
            ) {
                rawVal = got.value;
                if (got.id) wrappedId = got.id;
            } else {
                rawVal = got;
            }
        }
        if (
            rawVal &&
            typeof rawVal === "object" &&
            !Array.isArray(rawVal) &&
            Object.prototype.hasOwnProperty.call(rawVal, "type") &&
            Object.prototype.hasOwnProperty.call(rawVal, "value") &&
            String(rawVal.type || "").toLowerCase() === String(btype || "").toLowerCase()
        ) {
            if (!wrappedId && rawVal.id) wrappedId = rawVal.id;
            rawVal = rawVal.value;
        }

        var lowType = String(btype || "").toLowerCase();
        if (child.element) {
            if (lowType === "rich_text" || lowType === "richtext" || lowType === "paragraph") {
                var rtInput = findDraftailInputInScope(child.element, "");
                if (rtInput) {
                    rawVal = readLiveDraftailValue(rtInput);
                }
            } else if (rawVal && typeof rawVal === "object" && !Array.isArray(rawVal)) {
                var patched = Object.assign({}, rawVal);
                Object.keys(patched).forEach(function (k) {
                    if (!RICH_TEXT_KEYS[k]) return;
                    var subRt = findDraftailInputInScope(child.element, k);
                    if (subRt) {
                        patched[k] = readLiveDraftailValue(subRt);
                    }
                });
                rawVal = patched;
            }
        }

        var candidateId = child.id || wrappedId || (child.idInput && child.idInput.value) || "";
        if (!candidateId && child.prefix) {
            var idInp = document.querySelector('input[name="' + cssAttrEscape(child.prefix) + '-id"]');
            if (idInp && idInp.value) candidateId = idInp.value;
        }
        return {
            rawValue: rawVal,
            realId: normalizeRealBlockId(String(candidateId || ""))
        };
    }

    function listLiveStructureBlocks(fieldName) {
        var out = [];
        var rootBlock = getStreamFieldRootBlock(fieldName);
        if (rootBlock && Array.isArray(rootBlock.children)) {
            var liveIdx = 0;
            rootBlock.children.forEach(function (child) {
                if (!child || !child.type || isStreamChildDeleted(child)) return;
                var btype = String(child.type);
                var extracted = extractStructureBlockRawValue(child, btype);
                out.push({
                    field: fieldName,
                    id: extracted.realId,
                    index: liveIdx,
                    type: btype,
                    lowerType: btype.toLowerCase(),
                    rawValue: extracted.rawValue,
                    child: child,
                    element: child.element || null,
                    domPrefix: (child.block && child.block.prefix) ? String(child.block.prefix) : (child.prefix ? String(child.prefix) : "")
                });
                liveIdx += 1;
            });
            return out;
        }

        var countInput = document.querySelector('input[name="' + cssAttrEscape(fieldName) + '-count"]');
        var count = countInput ? parseInt(countInput.value || "0", 10) : 0;
        if (!count || count <= 0) return out;

        var domEntries = [];
        for (var i = 0; i < count; i += 1) {
            var prefix = fieldName + "-" + i;
            var deletedEl = document.querySelector('input[name="' + cssAttrEscape(prefix) + '-deleted"]');
            if (deletedEl && deletedEl.value === "1") continue;
            var typeEl = document.querySelector('input[name="' + cssAttrEscape(prefix) + '-type"]');
            if (!typeEl || !typeEl.value) continue;
            var orderEl = document.querySelector('input[name="' + cssAttrEscape(prefix) + '-order"]');
            var orderNum = orderEl && orderEl.value !== "" ? parseInt(orderEl.value, 10) : i;
            if (!isFinite(orderNum)) orderNum = i;
            domEntries.push({ i: i, prefix: prefix, typeEl: typeEl, order: orderNum });
        }

        domEntries.sort(function (a, b) {
            return a.order !== b.order ? (a.order - b.order) : (a.i - b.i);
        });

        domEntries.forEach(function (entry, liveIdx) {
            var prefix = entry.prefix;
            var btype = String(entry.typeEl.value);
            var singleValEl = document.querySelector('[name="' + cssAttrEscape(prefix) + '-value"]');
            var valObj;
            if (singleValEl) {
                valObj = singleValEl.draftailEditor ? readLiveDraftailValue(singleValEl) : singleValEl.value;
            } else {
                valObj = {};
                var subPrefix = prefix + "-value-";
                document.querySelectorAll('[name^="' + cssAttrEscape(subPrefix) + '"]').forEach(function (el) {
                    var subKey = el.name.slice(subPrefix.length);
                    if (!subKey || subKey.indexOf("-") !== -1) return;
                    if (el.type === "checkbox") {
                        valObj[subKey] = Boolean(el.checked);
                    } else if (el.draftailEditor) {
                        valObj[subKey] = readLiveDraftailValue(el);
                    } else {
                        valObj[subKey] = el.value;
                    }
                });
            }
            var containerEl = (singleValEl && singleValEl.closest("[data-streamfield-child]")) ||
                (entry.typeEl.closest("[data-streamfield-child]"));
            var idEl = document.querySelector('input[name="' + cssAttrEscape(prefix) + '-id"]');
            var realId = normalizeRealBlockId(idEl && idEl.value ? String(idEl.value) : "");
            out.push({
                field: fieldName,
                id: realId,
                index: liveIdx,
                type: btype,
                lowerType: btype.toLowerCase(),
                rawValue: valObj,
                child: null,
                element: containerEl || null,
                domPrefix: prefix + "-value"
            });
        });
        return out;
    }

    function collectStructureCheckBlocks(sourceFields) {
        var collected = [];
        var fields = Array.isArray(sourceFields) && sourceFields.length ? sourceFields : ["body"];
        fields.forEach(function (fieldName) {
            var liveBlocks = listLiveStructureBlocks(fieldName);
            liveBlocks.forEach(function (item) {
                collected.push({
                    field: item.field,
                    id: item.id,
                    index: item.index,
                    type: item.type,
                    value: sanitizeCollectedBlockValue(item.type, item.rawValue)
                });
            });
        });
        return stripHeavyRuntimePayloads(collected);
    }

    /**
     * 读取适配器声明的元数据输入白名单（存在即启用博客最小投影与配套交互规则）。
     * 不改动共享 collectLiveSourceBlocks，保持发布体检及其他页面类型沿用原有行为。
     */
    function getMetadataInputBlockFields(adapter) {
        var policy = adapter && adapter.metadata_input_policy;
        if (!policy || typeof policy !== "object" || Array.isArray(policy)) {
            return null;
        }
        var blockFields = policy.block_fields;
        if (!blockFields || typeof blockFields !== "object" || Array.isArray(blockFields)) {
            return null;
        }
        return blockFields;
    }

    function extractMetadataRichText(rawValue) {
        if (rawValue === null || rawValue === undefined) return "";
        if (typeof rawValue === "object" && !Array.isArray(rawValue) && Array.isArray(rawValue.blocks)) {
            var objLines = [];
            rawValue.blocks.forEach(function (blk) {
                if (!blk) return;
                var btype = String(blk.type || "unstyled");
                // Draftail atomic 块仅承载媒体/嵌入实体，不纳入元数据正文
                if (btype === "atomic") return;
                var txt = String(blk.text || "").trim();
                if (!txt) return;
                if (btype === "header-one") objLines.push("# " + txt);
                else if (btype === "header-two") objLines.push("## " + txt);
                else if (btype === "header-three") objLines.push("### " + txt);
                else if (btype === "header-four") objLines.push("#### " + txt);
                else if (btype === "unordered-list-item") objLines.push("- " + txt);
                else if (btype === "ordered-list-item") objLines.push("1. " + txt);
                else if (btype === "blockquote") objLines.push("> " + txt);
                else objLines.push(txt);
            });
            return objLines.join("\n").replace(UPLOAD_TOKEN_RE, "");
        }
        if (typeof rawValue !== "string") return "";
        var trimmed = rawValue.trim();
        if (!trimmed) return "";
        if (trimmed.charAt(0) === "{") {
            try {
                var parsed = JSON.parse(trimmed);
                if (parsed && typeof parsed === "object" && Array.isArray(parsed.blocks)) {
                    return extractMetadataRichText(parsed);
                }
            } catch (_e) {
                // 非 Draftail JSON 时退回字符串处理，不将原始 HTML 插入 DOM
            }
        }
        return draftailJsonToText(rawValue).replace(UPLOAD_TOKEN_RE, "");
    }

    function projectMetadataTableData(rawTableData) {
        var payload = null;
        if (typeof rawTableData === "string") {
            var trimmed = rawTableData.trim();
            if (!trimmed) return "";
            try {
                payload = JSON.parse(trimmed);
            } catch (_e) {
                return "";
            }
        } else if (rawTableData && typeof rawTableData === "object" && !Array.isArray(rawTableData)) {
            payload = rawTableData;
        } else {
            return "";
        }
        // 表格积木也接受旧的裸行数组；请求统一使用 rows 对象。
        var rows = Array.isArray(payload) ? payload : payload && payload.rows;
        if (!Array.isArray(rows) || rows.length === 0) return "";
        var projectedRows = [];
        for (var r = 0; r < rows.length; r += 1) {
            var row = rows[r];
            if (!Array.isArray(row)) return "";
            var outRow = [];
            for (var c = 0; c < row.length; c += 1) {
                var entry = row[c];
                if (entry && typeof entry === "object" && !Array.isArray(entry)) {
                    var cell = {
                        value: entry.value === undefined || entry.value === null
                            ? ""
                            : String(entry.value).replace(UPLOAD_TOKEN_RE, "")
                    };
                    ["rowspan", "colspan"].forEach(function (key) {
                        var span = entry[key];
                        var count = typeof span === "string" && /^\+?\d+$/.test(span.trim()) ? Number(span) : span;
                        if (Number.isSafeInteger(count) && count > 1) {
                            cell[key] = span;
                        }
                    });
                    if (typeof entry.header === "boolean") {
                        cell.header = entry.header;
                    }
                    outRow.push(cell);
                } else if (entry !== undefined && entry !== null) {
                    outRow.push({ value: String(entry).replace(UPLOAD_TOKEN_RE, "") });
                } else {
                    outRow.push({ value: "" });
                }
            }
            projectedRows.push(outRow);
        }
        return JSON.stringify({ rows: projectedRows });
    }

    function projectMetadataBlock(blockType, rawValue, blockFields) {
        if (typeof blockType !== "string" || !blockType) return null;
        if (!Object.prototype.hasOwnProperty.call(blockFields, blockType)) return null;
        var allowedFields = blockFields[blockType];
        var lowerType = blockType.toLowerCase();

        if (allowedFields === null) {
            var textVal = "";
            if (lowerType === "rich_text" || lowerType === "richtext" || lowerType === "paragraph") {
                textVal = extractMetadataRichText(rawValue);
            } else if (typeof rawValue === "string") {
                textVal = rawValue.replace(UPLOAD_TOKEN_RE, "");
            }
            if (!textVal.trim()) return null;
            return { type: blockType, value: textVal };
        }

        if (!Array.isArray(allowedFields)) return null;
        if (!rawValue || typeof rawValue !== "object" || Array.isArray(rawValue)) return null;

        var projected = {};
        allowedFields.forEach(function (fieldKey) {
            if (typeof fieldKey !== "string" || !fieldKey) return;
            if (!Object.prototype.hasOwnProperty.call(rawValue, fieldKey)) return;
            var val = rawValue[fieldKey];
            if (val === undefined || val === null) return;
            if (lowerType === "table" && fieldKey === "table_data") {
                projected[fieldKey] = projectMetadataTableData(val);
            } else if (RICH_TEXT_KEYS[fieldKey]) {
                projected[fieldKey] = extractMetadataRichText(val);
            } else if (typeof val === "boolean") {
                projected[fieldKey] = val;
            } else if (typeof val === "string") {
                projected[fieldKey] = val.replace(UPLOAD_TOKEN_RE, "");
            } else if (typeof val === "number") {
                projected[fieldKey] = val;
            }
        });

        if (lowerType === "media_text" && !String(projected.body || "").trim()) {
            return null;
        }
        if (lowerType === "code" && !String(projected.code || "").trim()) {
            return null;
        }
        if (lowerType === "table" && !projected.table_data) {
            return null;
        }
        if (Object.keys(projected).length === 0) {
            return null;
        }
        return { type: blockType, value: projected };
    }

    function getStreamFieldRootBlock(fieldName) {
        var rootEl = document.getElementById(fieldName + "-root");
        if (rootEl && rootEl.rootBlock && typeof rootEl.rootBlock.getValue === "function") {
            return rootEl.rootBlock;
        }
        return null;
    }

    function getBodyFieldName(adapter) {
        if (adapter && Array.isArray(adapter.source_fields) && adapter.source_fields.length > 0) {
            return String(adapter.source_fields[0] || "body");
        }
        return "body";
    }

    function isMarkdownBlockType(btype) {
        var low = String(btype || "").toLowerCase();
        return low === "markdown" || low === "markdown_block" || low === "md";
    }

    function listLiveMarkdownBlocks(fieldName) {
        var out = [];
        var rootBlock = getStreamFieldRootBlock(fieldName);
        if (rootBlock && Array.isArray(rootBlock.children)) {
            rootBlock.children.forEach(function (child, idx) {
                if (!child || !isMarkdownBlockType(child.type)) return;
                var text = "";
                if (child.block && typeof child.block.getValue === "function") {
                    text = child.block.getValue();
                } else if (typeof child.getValue === "function") {
                    text = child.getValue();
                } else if (child.element) {
                    var ta = child.element.querySelector("textarea");
                    text = ta ? ta.value : "";
                }
                text = String(text || "").replace(UPLOAD_TOKEN_RE, "");
                out.push({
                    index: idx,
                    id: child.id ? String(child.id) : ("idx-" + idx),
                    type: String(child.type),
                    text: text,
                    element: child.element || null,
                    child: child,
                    textarea: child.element ? child.element.querySelector("textarea") : null
                });
            });
            return out;
        }
        var countInput = document.querySelector('input[name="' + fieldName + '-count"]');
        var count = countInput ? parseInt(countInput.value || "0", 10) : 0;
        for (var i = 0; i < count; i += 1) {
            var prefix = fieldName + "-" + i;
            var deletedEl = document.querySelector('input[name="' + prefix + '-deleted"]');
            if (deletedEl && deletedEl.value === "1") continue;
            var typeEl = document.querySelector('input[name="' + prefix + '-type"]');
            if (!typeEl || !isMarkdownBlockType(typeEl.value)) continue;
            var taEl = document.querySelector('textarea[name="' + prefix + '-value"]');
            if (!taEl) continue;
            out.push({
                index: i,
                id: "dom-" + i,
                type: String(typeEl.value),
                text: String(taEl.value || "").replace(UPLOAD_TOKEN_RE, ""),
                element: taEl.closest("[data-streamfield-child]") || taEl.parentElement,
                child: null,
                textarea: taEl
            });
        }
        return out;
    }

    function findLiveMarkdownBlock(fieldName, targetId, targetIndex) {
        var blocks = listLiveMarkdownBlocks(fieldName);
        var i;
        if (targetId) {
            for (i = 0; i < blocks.length; i += 1) {
                if (blocks[i].id === targetId) return blocks[i];
            }
        }
        if (typeof targetIndex === "number" && targetIndex >= 0) {
            for (i = 0; i < blocks.length; i += 1) {
                if (blocks[i].index === targetIndex) return blocks[i];
            }
        }
        return null;
    }

    function setMarkdownBlockText(fieldName, blockRef, nextText) {
        var blk = findLiveMarkdownBlock(fieldName, blockRef && blockRef.id, blockRef && blockRef.index);
        if (!blk) return false;
        var val = String(nextText == null ? "" : nextText);
        if (blk.child) {
            if (blk.child.block && typeof blk.child.block.setState === "function") {
                blk.child.block.setState(val);
            } else if (typeof blk.child.setState === "function") {
                blk.child.setState(val);
            }
        }
        var ta = (blk.child && blk.child.block && blk.child.block.input) || blk.textarea;
        if (ta) {
            ta.value = val;
            ta.dispatchEvent(new Event("input", { bubbles: true }));
            ta.dispatchEvent(new Event("change", { bubbles: true }));
        }
        return true;
    }

    function locateSelectionInMarkdown(fullText, rawSelected, approxStart) {
        var source = String(fullText || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        var needle = String(rawSelected || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        if (!needle) return null;

        function findBestMatch(targetStr) {
            if (!targetStr) return null;
            if (
                typeof approxStart === "number" &&
                approxStart >= 0 &&
                source.slice(approxStart, approxStart + targetStr.length) === targetStr
            ) {
                return { start: approxStart, end: approxStart + targetStr.length, matched: targetStr };
            }
            var matches = [];
            var pos = 0;
            while (pos <= source.length) {
                var foundIdx = source.indexOf(targetStr, pos);
                if (foundIdx === -1) break;
                matches.push(foundIdx);
                pos = foundIdx + Math.max(1, targetStr.length);
            }
            if (matches.length === 0) return null;
            var best = matches[0];
            if (typeof approxStart === "number" && matches.length > 1) {
                var bestDist = Math.abs(best - approxStart);
                for (var k = 1; k < matches.length; k += 1) {
                    var d = Math.abs(matches[k] - approxStart);
                    if (d < bestDist) {
                        best = matches[k];
                        bestDist = d;
                    }
                }
            }
            return { start: best, end: best + targetStr.length, matched: targetStr };
        }

        var hit = findBestMatch(needle);
        if (!hit && needle.trim() && needle.trim() !== needle) {
            hit = findBestMatch(needle.trim());
        }
        return hit;
    }

    function captureActiveVditorSelection(bodyFieldName) {
        var mdBlocks = listLiveMarkdownBlocks(bodyFieldName);
        if (mdBlocks.length === 0) return null;

        var sel = window.getSelection ? window.getSelection() : null;
        if (sel && !sel.isCollapsed && sel.rangeCount > 0) {
            var anchorEl = sel.anchorNode
                ? (sel.anchorNode.nodeType === 1 ? sel.anchorNode : sel.anchorNode.parentElement)
                : null;
            var editableEl = anchorEl && anchorEl.closest
                ? anchorEl.closest(".vditor-sv, .vditor-ir, .vditor-wysiwyg")
                : null;
            if (editableEl) {
                var fieldRoot = editableEl.closest("[data-cb-vditor-field]");
                var ownerBlock = null;
                for (var i = 0; i < mdBlocks.length; i += 1) {
                    var blk = mdBlocks[i];
                    if (
                        (blk.element && fieldRoot && blk.element.contains(fieldRoot)) ||
                        (blk.textarea && fieldRoot && fieldRoot.contains(blk.textarea))
                    ) {
                        ownerBlock = blk;
                        break;
                    }
                }
                if (ownerBlock) {
                    var range = sel.getRangeAt(0);
                    var rawSelected = sel.toString();
                    var approxStart = 0;
                    try {
                        var preRange = document.createRange();
                        preRange.selectNodeContents(editableEl);
                        preRange.setEnd(range.startContainer, range.startOffset);
                        approxStart = preRange.toString().length;
                    } catch (_e) {
                        approxStart = 0;
                    }
                    var fullText = String(ownerBlock.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
                    var located = locateSelectionInMarkdown(fullText, rawSelected, approxStart);
                    if (located) {
                        return {
                            blockId: ownerBlock.id,
                            blockIndex: ownerBlock.index,
                            fullText: fullText,
                            selectedText: located.matched,
                            matchStart: located.start,
                            matchEnd: located.end,
                            contextBefore: fullText.slice(Math.max(0, located.start - 400), located.start),
                            contextAfter: fullText.slice(located.end, Math.min(fullText.length, located.end + 400))
                        };
                    }
                }
            }
        }

        var activeEl = document.activeElement;
        if (activeEl && activeEl.tagName === "TEXTAREA" && typeof activeEl.selectionStart === "number") {
            var sStart = activeEl.selectionStart;
            var sEnd = activeEl.selectionEnd;
            if (sEnd > sStart) {
                for (var j = 0; j < mdBlocks.length; j += 1) {
                    var mblk = mdBlocks[j];
                    if (mblk.textarea === activeEl || (mblk.element && mblk.element.contains(activeEl))) {
                        var taText = String(activeEl.value || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
                        return {
                            blockId: mblk.id,
                            blockIndex: mblk.index,
                            fullText: taText,
                            selectedText: taText.slice(sStart, sEnd),
                            matchStart: sStart,
                            matchEnd: sEnd,
                            contextBefore: taText.slice(Math.max(0, sStart - 400), sStart),
                            contextAfter: taText.slice(sEnd, Math.min(taText.length, sEnd + 400))
                        };
                    }
                }
            }
        }
        return null;
    }

    function collectStreamFieldBlocksFromDom(fieldName) {
        var countInput = document.querySelector('input[name="' + fieldName + '-count"]');
        var count = countInput ? parseInt(countInput.value || "0", 10) : 0;
        if (!count || count <= 0) return [];
        var result = [];
        for (var i = 0; i < count; i += 1) {
            var prefix = fieldName + "-" + i;
            var deletedEl = document.querySelector('input[name="' + prefix + '-deleted"]');
            if (deletedEl && deletedEl.value === "1") continue;
            var typeEl = document.querySelector('input[name="' + prefix + '-type"]');
            if (!typeEl || !typeEl.value) continue;
            var btype = String(typeEl.value);
            var singleValEl = document.querySelector('[name="' + prefix + '-value"]');
            if (singleValEl) {
                result.push({
                    type: btype,
                    value: sanitizeCollectedBlockValue(btype, singleValEl.value)
                });
                continue;
            }
            var subPrefix = prefix + "-value-";
            var subInputs = document.querySelectorAll('[name^="' + subPrefix + '"]');
            var obj = {};
            subInputs.forEach(function (el) {
                var subKey = el.name.slice(subPrefix.length);
                if (!subKey || subKey.indexOf("-") !== -1) return;
                if (el.type === "checkbox") {
                    obj[subKey] = Boolean(el.checked);
                } else {
                    obj[subKey] = el.value;
                }
            });
            result.push({
                type: btype,
                value: sanitizeCollectedBlockValue(btype, obj)
            });
        }
        return result;
    }

    function collectLiveSourceBlocks(sourceFields) {
        var collected = [];
        var fields = Array.isArray(sourceFields) && sourceFields.length ? sourceFields : ["body"];
        fields.forEach(function (fieldName) {
            var rootBlock = getStreamFieldRootBlock(fieldName);
            if (rootBlock) {
                var rawItems = rootBlock.getValue() || [];
                rawItems.forEach(function (item) {
                    if (!item || !item.type) return;
                    collected.push({
                        type: item.type,
                        value: sanitizeCollectedBlockValue(item.type, item.value)
                    });
                });
            } else {
                collected = collected.concat(collectStreamFieldBlocksFromDom(fieldName));
            }
        });
        return stripHeavyRuntimePayloads(collected);
    }

    function collectMetadataStreamFieldBlocksFromDom(fieldName, blockFields) {
        var countInput = document.querySelector('input[name="' + fieldName + '-count"]');
        var count = countInput ? parseInt(countInput.value || "0", 10) : 0;
        if (!count || count <= 0) return [];
        var result = [];
        for (var i = 0; i < count; i += 1) {
            var prefix = fieldName + "-" + i;
            var deletedEl = document.querySelector('input[name="' + prefix + '-deleted"]');
            if (deletedEl && deletedEl.value === "1") continue;
            var typeEl = document.querySelector('input[name="' + prefix + '-type"]');
            if (!typeEl || !typeEl.value) continue;
            var btype = String(typeEl.value);
            if (!Object.prototype.hasOwnProperty.call(blockFields, btype)) continue;
            var allowedFields = blockFields[btype];
            var projectedBlock = null;
            if (allowedFields === null) {
                var singleValEl = document.querySelector('[name="' + prefix + '-value"]');
                if (singleValEl) {
                    projectedBlock = projectMetadataBlock(btype, singleValEl.value, blockFields);
                }
            } else if (Array.isArray(allowedFields)) {
                var rawObj = {};
                allowedFields.forEach(function (subKey) {
                    if (typeof subKey !== "string" || !/^[A-Za-z0-9_]+$/.test(subKey)) return;
                    var subEl = document.querySelector('[name="' + prefix + '-value-' + subKey + '"]');
                    if (!subEl) return;
                    rawObj[subKey] = subEl.type === "checkbox" ? Boolean(subEl.checked) : subEl.value;
                });
                projectedBlock = projectMetadataBlock(btype, rawObj, blockFields);
            }
            if (projectedBlock) {
                result.push(projectedBlock);
            }
        }
        return result;
    }

    function collectMetadataSourceBlocks(sourceFields, blockFields) {
        if (!blockFields) {
            return collectLiveSourceBlocks(sourceFields);
        }
        var collected = [];
        var fields = Array.isArray(sourceFields) && sourceFields.length ? sourceFields : ["body"];
        fields.forEach(function (fieldName) {
            var rootBlock = getStreamFieldRootBlock(fieldName);
            if (rootBlock) {
                var rawItems = rootBlock.getValue() || [];
                rawItems.forEach(function (item) {
                    if (!item || !item.type) return;
                    var projected = projectMetadataBlock(String(item.type), item.value, blockFields);
                    if (projected) {
                        collected.push(projected);
                    }
                });
            } else {
                collected = collected.concat(collectMetadataStreamFieldBlocksFromDom(fieldName, blockFields));
            }
        });
        return collected;
    }

    function isStreamFieldEmpty(fieldName) {
        var rootBlock = getStreamFieldRootBlock(fieldName);
        if (rootBlock && Array.isArray(rootBlock.children)) {
            return rootBlock.children.length === 0;
        }
        var domBlocks = collectStreamFieldBlocksFromDom(fieldName);
        return domBlocks.length === 0;
    }

    function findFieldElement(spec) {
        if (spec.dom_selector) {
            var explicitEl = document.querySelector(spec.dom_selector);
            if (explicitEl) return explicitEl;
        }
        var form = document.getElementById("page-edit-form") || document.querySelector("form[data-edit-form]");
        if (form) {
            var inside = form.querySelector('[name="' + spec.field_name + '"]');
            if (inside) return inside;
        }
        return document.querySelector('[name="' + spec.field_name + '"]');
    }

    function readTagsFromInput(el) {
        if (!el) return [];
        if (window.jQuery && window.jQuery.fn && typeof window.jQuery.fn.tagit === "function") {
            var $el = window.jQuery(el);
            if ($el.data("ui-tagit") || $el.data("uiTagit")) {
                try {
                    var assigned = $el.tagit("assignedTags");
                    if (Array.isArray(assigned)) return assigned.slice();
                } catch (_e) {
                    // fallback to raw input value
                }
            }
        }
        return String(el.value || "")
            .split(",")
            .map(function (s) { return s.trim(); })
            .filter(Boolean);
    }

    function writeTagsToInput(el, tagsList) {
        if (!el) return;
        var clean = (tagsList || []).map(function (t) { return String(t || "").trim(); }).filter(Boolean);
        if (window.jQuery && window.jQuery.fn && typeof window.jQuery.fn.tagit === "function") {
            var $el = window.jQuery(el);
            if ($el.data("ui-tagit") || $el.data("uiTagit")) {
                try {
                    $el.tagit("removeAll");
                    clean.forEach(function (t) {
                        $el.tagit("createTag", t);
                    });
                    el.dispatchEvent(new Event("input", { bubbles: true }));
                    el.dispatchEvent(new Event("change", { bubbles: true }));
                    return;
                } catch (_e) {
                    // fallback below
                }
            }
        }
        el.value = clean.join(", ");
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
    }

    function cloneJsonValue(val) {
        if (val === undefined) return undefined;
        try {
            return JSON.parse(JSON.stringify(val));
        } catch (_e) {
            return val;
        }
    }

    function htmlOrTextToDraftailStateJson(raw) {
        var str = String(raw == null ? "" : raw).trim();
        if (!str) {
            return JSON.stringify({ blocks: [], entityMap: {} });
        }
        if (str.charAt(0) === "{") {
            try {
                var parsed = JSON.parse(str);
                if (parsed && Array.isArray(parsed.blocks)) {
                    return str;
                }
            } catch (_e) {
                // fall through to parse as HTML/text
            }
        }
        var blocks = [];
        var keySeq = 0;
        function pushBlock(text, blockType) {
            var clean = String(text || "").replace(/\s+/g, " ").trim();
            if (!clean) return;
            keySeq += 1;
            blocks.push({
                key: "ai" + keySeq.toString(36) + Math.random().toString(36).slice(2, 6),
                text: clean,
                type: blockType || "unstyled",
                depth: 0,
                inlineStyleRanges: [],
                entityRanges: [],
                data: {}
            });
        }
        if (str.indexOf("<") !== -1 && typeof window.DOMParser === "function") {
            try {
                var doc = new window.DOMParser().parseFromString(str, "text/html");
                var nodes = doc.body ? Array.from(doc.body.children) : [];
                nodes.forEach(function (node) {
                    var tag = String(node.tagName || "").toLowerCase();
                    if (tag === "ul" || tag === "ol") {
                        var bType = tag === "ol" ? "ordered-list-item" : "unordered-list-item";
                        Array.from(node.querySelectorAll("li")).forEach(function (li) {
                            pushBlock(li.textContent, bType);
                        });
                    } else {
                        pushBlock(node.textContent, "unstyled");
                    }
                });
            } catch (_e) {
                // fallback to plain lines below
            }
        }
        if (blocks.length === 0) {
            str.replace(/<[^>]+>/g, "\n").split(/\r?\n/).forEach(function (line) {
                pushBlock(line, "unstyled");
            });
        }
        return JSON.stringify({ blocks: blocks, entityMap: {} });
    }

    function prepareBlockForStreamInsert(blk) {
        var copy = cloneJsonValue(blk);
        if (!copy || !copy.type) return copy;
        if (copy.type === "rich_text") {
            copy.value = htmlOrTextToDraftailStateJson(copy.value);
        } else if (copy.type === "lead" && copy.value && typeof copy.value === "object") {
            ["overview", "summary", "prerequisites"].forEach(function (k) {
                if (Object.prototype.hasOwnProperty.call(copy.value, k)) {
                    copy.value[k] = htmlOrTextToDraftailStateJson(copy.value[k]);
                }
            });
        } else if (copy.type === "step" && copy.value && typeof copy.value === "object") {
            ["content", "body"].forEach(function (k) {
                if (Object.prototype.hasOwnProperty.call(copy.value, k)) {
                    copy.value[k] = htmlOrTextToDraftailStateJson(copy.value[k]);
                }
            });
        }
        return copy;
    }

    function areStringArraysEqual(a, b) {
        if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
        for (var i = 0; i < a.length; i += 1) {
            if (String(a[i]) !== String(b[i])) return false;
        }
        return true;
    }

    function readStreamFieldComparableState(fieldName, rootBlock) {
        if (rootBlock && typeof rootBlock.getState === "function") {
            return JSON.stringify(rootBlock.getState() || []);
        }
        if (rootBlock && typeof rootBlock.getValue === "function") {
            return JSON.stringify(rootBlock.getValue() || []);
        }
        return JSON.stringify(collectStreamFieldBlocksFromDom(fieldName));
    }

    var IMAGE_BLOCK_TYPES = {
        image: true,
        media_text: true,
        step: true
    };

    function parseImageIdValue(rawVal) {
        if (rawVal === null || rawVal === undefined) return null;
        var candidate = rawVal;
        if (typeof rawVal === "object") {
            candidate = rawVal.id !== undefined ? rawVal.id : (rawVal.pk !== undefined ? rawVal.pk : rawVal.value);
        }
        var str = String(candidate == null ? "" : candidate).trim();
        if (!/^\d+$/.test(str)) return null;
        var num = parseInt(str, 10);
        return num > 0 ? num : null;
    }

    function extractReadableTextFromBlock(blockType, rawValue) {
        var btype = String(blockType || "").toLowerCase();
        var val = sanitizeCollectedBlockValue(btype, rawValue);
        if (val === null || val === undefined) return "";
        if (typeof val === "string") return val.trim();
        if (typeof val !== "object") return "";

        if (btype === "heading") {
            return String(val.text || val.title || "").trim();
        }
        if (btype === "lead") {
            return [val.title, val.prerequisites, val.overview].filter(Boolean).join("\n").trim();
        }
        if (btype === "step") {
            return [val.title, val.content, val.code_snippet, val.image_caption].filter(Boolean).join("\n").trim();
        }
        if (btype === "media_text") {
            return [val.caption, val.body].filter(Boolean).join("\n").trim();
        }
        if (btype === "tip") {
            return [val.title, val.content].filter(Boolean).join("\n").trim();
        }
        if (btype === "faq") {
            return [val.question, val.answer].filter(Boolean).join("\n").trim();
        }
        if (btype === "code") {
            return String(val.code || "").trim();
        }
        if (btype === "reference") {
            return [val.title, val.description].filter(Boolean).join(" ").trim();
        }
        if (btype === "image") {
            return [val.caption, val.alt_text].filter(Boolean).join(" ").trim();
        }
        var parts = [];
        Object.keys(val).forEach(function (k) {
            if (typeof val[k] === "string" && val[k].trim()) {
                parts.push(val[k].trim());
            }
        });
        return parts.join("\n").trim();
    }

    function listAllLiveStreamBlocks(fieldName) {
        var rootBlock = getStreamFieldRootBlock(fieldName);
        var out = [];
        if (rootBlock && Array.isArray(rootBlock.children)) {
            rootBlock.children.forEach(function (child, idx) {
                if (!child || !child.type) return;
                var btype = String(child.type).toLowerCase();
                var rawVal = typeof child.getValue === "function" ? child.getValue() : null;
                var stableId = child.id
                    ? String(child.id)
                    : ((child.block && child.block.prefix) ? ("prefix-" + String(child.block.prefix)) : ("idx-" + idx));
                out.push({
                    index: idx,
                    id: stableId,
                    type: btype,
                    rawValue: rawVal,
                    readableText: extractReadableTextFromBlock(btype, rawVal),
                    child: child,
                    element: child.element || null,
                    domPrefix: (child.block && child.block.prefix) ? String(child.block.prefix) : ""
                });
            });
            return out;
        }

        var countInput = document.querySelector('input[name="' + fieldName + '-count"]');
        var count = countInput ? parseInt(countInput.value || "0", 10) : 0;
        for (var i = 0; i < count; i += 1) {
            var prefix = fieldName + "-" + i;
            var deletedEl = document.querySelector('input[name="' + prefix + '-deleted"]');
            if (deletedEl && deletedEl.value === "1") continue;
            var typeEl = document.querySelector('input[name="' + prefix + '-type"]');
            if (!typeEl || !typeEl.value) continue;
            var btype = String(typeEl.value).toLowerCase();
            var singleValEl = document.querySelector('[name="' + prefix + '-value"]');
            var valObj;
            if (singleValEl) {
                valObj = singleValEl.value;
            } else {
                valObj = {};
                var subPrefix = prefix + "-value-";
                document.querySelectorAll('[name^="' + subPrefix + '"]').forEach(function (el) {
                    var subKey = el.name.slice(subPrefix.length);
                    if (!subKey || subKey.indexOf("-") !== -1) return;
                    valObj[subKey] = el.type === "checkbox" ? Boolean(el.checked) : el.value;
                });
            }
            var containerEl = (singleValEl && singleValEl.closest("[data-streamfield-child]")) ||
                (typeEl.closest("[data-streamfield-child]"));
            var idEl = document.querySelector('input[name="' + prefix + '-id"]');
            var domId = (idEl && idEl.value) ? String(idEl.value) : ("dom-" + i);
            out.push({
                index: i,
                id: domId,
                type: btype,
                rawValue: valObj,
                readableText: extractReadableTextFromBlock(btype, valObj),
                child: null,
                element: containerEl || null,
                domPrefix: prefix + "-value"
            });
        }
        return out;
    }

    function findLiveStreamBlockItem(fieldName, blockId, blockIndex) {
        var items = listAllLiveStreamBlocks(fieldName);
        var i;
        if (blockId) {
            for (i = 0; i < items.length; i += 1) {
                if (items[i].id === blockId) return items[i];
            }
            // 目标项明确带有 blockId 时，严禁在找不到时退回 blockIndex 下标匹配，防止删块或重排后错位命中他块
            return null;
        }
        if (typeof blockIndex === "number" && blockIndex >= 0) {
            for (i = 0; i < items.length; i += 1) {
                if (items[i].index === blockIndex) return items[i];
            }
        }
        return null;
    }

    function readStreamSubFieldValue(blockItem, subKey) {
        if (!blockItem) return "";
        if (blockItem.child && blockItem.child.block && blockItem.child.block.childBlocks && blockItem.child.block.childBlocks[subKey]) {
            try {
                var val = blockItem.child.block.childBlocks[subKey].getValue();
                return val == null ? "" : String(val);
            } catch (_e) {
                // fallback below
            }
        }
        if (blockItem.rawValue && typeof blockItem.rawValue === "object" && blockItem.rawValue[subKey] !== undefined && blockItem.rawValue[subKey] !== null) {
            return String(blockItem.rawValue[subKey]);
        }
        var scope = blockItem.element || document;
        var inp = blockItem.domPrefix
            ? scope.querySelector('[name="' + blockItem.domPrefix + "-" + subKey + '"]')
            : scope.querySelector('[name$="-' + subKey + '"]');
        return inp ? String(inp.value || "") : "";
    }

    function writeStreamSubFieldValue(blockItem, subKey, nextVal) {
        if (!blockItem) return false;
        var val = String(nextVal == null ? "" : nextVal);
        var updated = false;
        if (blockItem.child && blockItem.child.block && blockItem.child.block.childBlocks && blockItem.child.block.childBlocks[subKey]) {
            var cb = blockItem.child.block.childBlocks[subKey];
            if (typeof cb.setState === "function") {
                cb.setState(val);
                updated = true;
            }
        }
        var scope = blockItem.element || document;
        var inputEl = null;
        if (blockItem.domPrefix) {
            inputEl = scope.querySelector('[name="' + blockItem.domPrefix + "-" + subKey + '"]');
        }
        if (!inputEl && blockItem.element) {
            inputEl = blockItem.element.querySelector('[data-contentpath="' + subKey + '"] input, [data-contentpath="' + subKey + '"] textarea') ||
                blockItem.element.querySelector('[name$="-' + subKey + '"]');
        }
        if (inputEl) {
            inputEl.value = val;
            inputEl.dispatchEvent(new Event("input", { bubbles: true }));
            inputEl.dispatchEvent(new Event("change", { bubbles: true }));
            updated = true;
        }
        return updated;
    }

    function readImageIdFromStreamBlockItem(item) {
        if (!item) return null;
        var rawImgVal = null;
        if (item.child && item.child.block && item.child.block.childBlocks && item.child.block.childBlocks.image) {
            try {
                rawImgVal = item.child.block.childBlocks.image.getValue();
            } catch (_e) {
                rawImgVal = null;
            }
        }
        if ((rawImgVal === null || rawImgVal === "") && item.rawValue && typeof item.rawValue === "object") {
            rawImgVal = item.rawValue.image;
        }
        if ((rawImgVal === null || rawImgVal === "") && item.element) {
            var domImgInp = item.element.querySelector('[name$="-image"]');
            if (domImgInp) rawImgInp = domImgInp.value;
        }
        return parseImageIdValue(rawImgVal);
    }

    function scanLiveImageBlocks(fieldName) {
        var items = listAllLiveStreamBlocks(fieldName);
        var results = [];

        items.forEach(function (item, seqIdx) {
            if (!IMAGE_BLOCK_TYPES[item.type]) return;

            var rawImgVal = null;
            if (item.child && item.child.block && item.child.block.childBlocks && item.child.block.childBlocks.image) {
                try {
                    rawImgVal = item.child.block.childBlocks.image.getValue();
                } catch (_e) {
                    rawImgVal = null;
                }
            }
            if ((rawImgVal === null || rawImgVal === "") && item.rawValue && typeof item.rawValue === "object") {
                rawImgVal = item.rawValue.image;
            }
            if ((rawImgVal === null || rawImgVal === "") && item.element) {
                var domImgInp = item.element.querySelector('[name$="-image"]');
                if (domImgInp) rawImgVal = domImgInp.value;
            }

            var imageId = readImageIdFromStreamBlockItem(item);
            if (!imageId) return;

            var imageTitle = "";
            if (item.child && item.child.block && item.child.block.childBlocks && item.child.block.childBlocks.image) {
                try {
                    var imgState = item.child.block.childBlocks.image.getState();
                    if (imgState && typeof imgState === "object" && imgState.title) {
                        imageTitle = String(imgState.title).trim();
                    }
                } catch (_e) {
                    // ignore
                }
            }
            if (!imageTitle && item.element) {
                var titleNode = item.element.querySelector("[data-chooser-title]");
                if (titleNode && titleNode.textContent) {
                    imageTitle = titleNode.textContent.trim();
                }
            }

            // 提取前后相邻积木文本，各取约 300 字作为语境参考
            var beforeParts = [];
            var beforeChars = 0;
            for (var b = seqIdx - 1; b >= 0 && beforeChars < 350; b -= 1) {
                var bTxt = items[b].readableText;
                if (bTxt) {
                    beforeParts.unshift(bTxt);
                    beforeChars += bTxt.length;
                }
            }
            if (item.type === "step" && item.rawValue && typeof item.rawValue === "object") {
                var stepOwn = [
                    item.rawValue.title ? String(item.rawValue.title).trim() : "",
                    draftailJsonToText(item.rawValue.content)
                ].filter(Boolean).join("\n");
                if (stepOwn) beforeParts.push(stepOwn);
            }
            var contextBefore = beforeParts.join("\n").trim();
            if (contextBefore.length > 300) {
                contextBefore = contextBefore.slice(contextBefore.length - 300);
            }

            var afterParts = [];
            var afterChars = 0;
            if (item.type === "media_text" && item.rawValue && typeof item.rawValue === "object") {
                var mtBody = draftailJsonToText(item.rawValue.body);
                if (mtBody) {
                    afterParts.push(mtBody);
                    afterChars += mtBody.length;
                }
            }
            for (var a = seqIdx + 1; a < items.length && afterChars < 350; a += 1) {
                var aTxt = items[a].readableText;
                if (aTxt) {
                    afterParts.push(aTxt);
                    afterChars += aTxt.length;
                }
            }
            var contextAfter = afterParts.join("\n").trim();
            if (contextAfter.length > 300) {
                contextAfter = contextAfter.slice(0, 300);
            }

            var isStep = item.type === "step";
            var captionField = isStep ? "image_caption" : "caption";
            var altField = isStep ? "" : "alt_text";
            var blockLabel = item.type === "media_text"
                ? "图文并排"
                : (isStep ? "操作步骤配图" : "图片");

            results.push({
                blockId: item.id,
                blockIndex: item.index,
                seqNumber: seqIdx + 1,
                blockType: item.type,
                blockLabel: blockLabel,
                imageId: imageId,
                imageTitle: imageTitle,
                captionField: captionField,
                altField: altField,
                currentCaption: readStreamSubFieldValue(item, captionField),
                currentAlt: altField ? readStreamSubFieldValue(item, altField) : "",
                contextBefore: contextBefore,
                contextAfter: contextAfter
            });
        });

        return results;
    }

    function copyTextToClipboard(text, btnEl) {
        var origLabel = btnEl.textContent;
        function markCopied() {
            btnEl.textContent = "已复制";
            setTimeout(function () { btnEl.textContent = origLabel; }, 1600);
        }
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            navigator.clipboard.writeText(text).then(markCopied).catch(function () {
                fallbackCopy(text, markCopied);
            });
        } else {
            fallbackCopy(text, markCopied);
        }
    }

    function fallbackCopy(text, done) {
        var tmp = document.createElement("textarea");
        tmp.value = text;
        tmp.setAttribute("readonly", "readonly");
        tmp.style.position = "fixed";
        tmp.style.left = "-9999px";
        document.body.appendChild(tmp);
        tmp.select();
        try {
            document.execCommand("copy");
            if (done) done();
        } finally {
            tmp.remove();
        }
    }

    function formatChoiceLabel(spec, code) {
        var choices = spec.choices || [];
        for (var i = 0; i < choices.length; i += 1) {
            if (String(choices[i].value) === String(code)) {
                return choices[i].label + " (" + code + ")";
            }
        }
        return String(code || "");
    }

    function applyTitleWithOptionalSlugSync(titleEl, nextTitle, isCreateMode) {
        if (!titleEl) return null;
        var beforeVal = String(titleEl.value !== undefined && titleEl.value !== null ? titleEl.value : "");
        var shouldSyncNewSlug = false;
        var slugEl = null;
        if (isCreateMode) {
            slugEl = document.querySelector("#id_slug");
            if (slugEl && !String(slugEl.value || "").trim()) {
                shouldSyncNewSlug = true;
                // 先派发 focus 触发 Wagtail 8.1 原生 w-sync#check，允许后续由 title 自动推导新建页 slug
                titleEl.dispatchEvent(new Event("focus", { bubbles: true }));
            }
        }
        titleEl.value = String(nextTitle);
        titleEl.dispatchEvent(new Event("input", { bubbles: true }));
        if (shouldSyncNewSlug) {
            titleEl.dispatchEvent(new Event("keyup", { bubbles: true }));
        }
        titleEl.dispatchEvent(new Event("change", { bubbles: true }));
        if (shouldSyncNewSlug) {
            titleEl.dispatchEvent(new Event("blur", { bubbles: true }));
        }
        return {
            before: beforeVal,
            applied: String(titleEl.value !== undefined && titleEl.value !== null ? titleEl.value : ""),
            syncedNewSlug: shouldSyncNewSlug,
            slugEl: slugEl
        };
    }

    function collectLivePageMeta(adapter) {
        var targetFields = Array.isArray(adapter.target_fields) ? adapter.target_fields : [];
        var specMap = {};
        targetFields.forEach(function (spec) {
            if (spec && spec.field_name) specMap[spec.field_name] = spec;
        });

        var titleEl = specMap.title
            ? findFieldElement(specMap.title)
            : document.querySelector('#id_title, [name="title"]');
        var titleVal = titleEl ? String(titleEl.value || "").trim() : "";

        var summaryOrIntro = "";
        var extra = {};
        if (specMap.summary) {
            var sumEl = findFieldElement(specMap.summary);
            summaryOrIntro = sumEl
                ? (sumEl.draftailEditor ? draftailJsonToText(readLiveDraftailValue(sumEl)).trim() : String(sumEl.value || "").trim())
                : "";
        } else if (specMap.intro) {
            if (specMap.intro.kind === "streamfield_single_markdown") {
                var introBlocks = collectLiveSourceBlocks(["intro"]);
                extra.intro = introBlocks;
                summaryOrIntro = introBlocks.map(function (blk) {
                    if (!blk) return "";
                    if (typeof blk.value === "string") return blk.value.trim();
                    if (blk.value && typeof blk.value === "object") {
                        return String(blk.value.markdown || blk.value.text || blk.value.content || "").trim();
                    }
                    return "";
                }).filter(Boolean).join("\n");
            } else {
                var introEl = findFieldElement(specMap.intro);
                summaryOrIntro = introEl
                    ? (introEl.draftailEditor ? draftailJsonToText(readLiveDraftailValue(introEl)).trim() : String(introEl.value || "").trim())
                    : "";
                extra.intro = summaryOrIntro;
            }
        }

        var tagEl = specMap.tags
            ? findFieldElement(specMap.tags)
            : document.querySelector('#id_tags, [name="tags"]');
        var tagsList = tagEl ? readTagsFromInput(tagEl) : [];

        var coverEl = document.querySelector('#id_featured_image, [name="featured_image"]');
        var hasCover = coverEl ? Boolean(String(coverEl.value || "").trim()) : null;

        var topicEl = document.querySelector('#id_topic, [name="topic"]');
        if (topicEl) {
            extra.topic = String(topicEl.value || "").trim();
        }
        var repoEl = document.querySelector('#id_repo_url, [name="repo_url"]');
        if (repoEl) {
            extra.repo_url = String(repoEl.value || "").trim();
        }

        return {
            title: titleVal,
            summary_or_intro: summaryOrIntro,
            tags: tagsList,
            has_cover: hasCover,
            extra: extra
        };
    }

    function mountAssistantUI(routeCtx, bootstrapData) {
        var cfg = getConfig();
        var adapter = bootstrapData.adapter || {};
        var templates = bootstrapData.templates || [];
        var defaultTpl = bootstrapData.default_template || {};
        var aiStatus = bootstrapData.ai_status || {};
        var visionStatus = bootstrapData.vision_status || {};
        var outlineStyles = Array.isArray(bootstrapData.outline_styles) ? bootstrapData.outline_styles : [];
        var rewriteActions = Array.isArray(bootstrapData.rewrite_actions) ? bootstrapData.rewrite_actions : [];
        var endpoints = Object.assign({}, cfg.endpoints || {}, bootstrapData.endpoints || {});
        var analyticsOperationsUrl = bootstrapData.analytics_operations_url || "";
        var generateUrl = endpoints.generate || cfg.generateUrl || "";
        var outlineUrl = endpoints.outline || cfg.outlineUrl || "";
        var rewriteUrl = endpoints.rewrite || cfg.rewriteUrl || "";
        var structureCheckUrl = endpoints.structure_check || cfg.structureCheckUrl || "";
        var imageAnnotateUrl = endpoints.image_annotate || cfg.imageAnnotateUrl || "";
        var bodyFieldName = getBodyFieldName(adapter);
        var metadataBlockFields = getMetadataInputBlockFields(adapter);
        var hasMetadataPolicy = Boolean(metadataBlockFields);
        var supportedAbilities = Array.isArray(adapter.supported_abilities) && adapter.supported_abilities.length
            ? adapter.supported_abilities
            : ["metadata"];

        var lastSnapshot = null;
        var lastResponse = null;
        var lastOutlineResponse = null;
        var lastOutlineSnapshot = null;
        var lastRewriteResponse = null;
        var lastRewriteSnapshot = null;
        var cachedVditorSelection = null;
        var rewriteTarget = { mode: "manual", blockId: "", blockIndex: -1, originalBlockText: "", matchStart: 0, matchEnd: 0, contextBefore: "", contextAfter: "" };
        var activeDiffView = "both";
        var activeTabKey = "";
        var structureCheckState = {
            requestId: 0,
            snapshot: null,
            stale: false,
            maybeDirty: false,
            hasResult: false
        };
        var activeLocateHighlight = { el: null, timer: null };
        var locateToastTimer = null;
        var structureStaleBanner = null;

        function buildBasePayload() {
            var p = {
                type_key: adapter.type_key
            };
            if (routeCtx.mode === "edit") {
                p.page_id = routeCtx.pageId;
            } else {
                p.parent_id = routeCtx.parentId;
                p.app_label = routeCtx.appLabel;
                p.model = routeCtx.model;
            }
            return p;
        }

        function setBoxFeedback(boxEl, text, tone) {
            if (!text) {
                boxEl.hidden = true;
                boxEl.textContent = "";
                return;
            }
            boxEl.hidden = false;
            boxEl.className = "cai-banner" + (tone ? " cai-banner--" + tone : "");
            boxEl.textContent = text;
        }

        function clearContainer(el) {
            while (el.firstChild) {
                el.removeChild(el.firstChild);
            }
        }

        function appendRuntimeMeta(container, data, sourceTextMap) {
            var warnings = Array.isArray(data.warnings) ? data.warnings : [];
            if (warnings.length > 0) {
                var warnCard = document.createElement("div");
                warnCard.className = "cai-banner cai-banner--warn";
                warnCard.textContent = warnings.join(" ");
                container.appendChild(warnCard);
            }
            var rt = data.runtime || {};
            var metaLine = document.createElement("div");
            metaLine.className = "cai-note";
            var sourceLabel = (sourceTextMap && sourceTextMap[data.source]) ||
                (data.source === "ai" ? "外部模型" : "本地确定性规则");
            metaLine.textContent =
                "生成来源：" + sourceLabel +
                (rt.channel_name ? (" · 渠道：" + rt.channel_name) : "") +
                (rt.model_name ? (" / " + rt.model_name) : "") +
                (rt.latency_ms ? (" · 耗时 " + rt.latency_ms + " ms") : "");
            container.appendChild(metaLine);
        }

        function postJson(url, payload) {
            return window.fetch(url, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(),
                    "Accept": "application/json"
                },
                body: JSON.stringify(payload)
            }).then(function (resp) {
                return resp.json().then(function (data) {
                    return { httpOk: resp.ok, status: resp.status, data: data };
                });
            });
        }

        // 1. 注入页面顶栏触发按钮（不覆盖任何 Wagtail 原生模板）
        var triggerBtn = document.createElement("button");
        triggerBtn.type = "button";
        triggerBtn.className = "cai-trigger-btn";
        triggerBtn.setAttribute("data-cai-trigger", "true");
        triggerBtn.setAttribute("aria-haspopup", "dialog");
        triggerBtn.appendChild(createSparkIcon());
        var btnText = document.createElement("span");
        btnText.textContent = "AI 创作助手";
        triggerBtn.appendChild(btnText);

        var headerActions = document.getElementById("w-slim-header-buttons");
        var headerContainer = document.querySelector(".w-slim-header .sm\\:w-justify-end");
        if (headerActions) {
            headerActions.appendChild(triggerBtn);
        } else if (headerContainer) {
            headerContainer.insertBefore(triggerBtn, headerContainer.firstChild);
        } else {
            triggerBtn.classList.add("cai-trigger-btn--floating");
            document.body.appendChild(triggerBtn);
        }

        // 2. 构建右侧轻量抽屉 DOM（纯 DOM API 构建）
        var backdrop = document.createElement("div");
        backdrop.className = "cai-drawer-backdrop";
        backdrop.setAttribute("aria-hidden", "true");

        var panel = document.createElement("div");
        panel.className = "cai-drawer-panel";
        panel.setAttribute("role", "dialog");
        panel.setAttribute("aria-modal", "true");
        panel.setAttribute("aria-labelledby", "cai-drawer-title");
        backdrop.appendChild(panel);

        // Header
        var drawerHeader = document.createElement("div");
        drawerHeader.className = "cai-drawer-header";
        var titleWrap = document.createElement("div");
        titleWrap.className = "cai-drawer-title-wrap";
        titleWrap.appendChild(createSparkIcon());
        var drawerTitle = document.createElement("h2");
        drawerTitle.id = "cai-drawer-title";
        drawerTitle.className = "cai-drawer-title";
        drawerTitle.textContent = "AI 创作助手 · " + (adapter.label || "页面写作辅助");
        titleWrap.appendChild(drawerTitle);
        drawerHeader.appendChild(titleWrap);

        var closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "button button-small button-secondary";
        closeBtn.textContent = "关闭";
        drawerHeader.appendChild(closeBtn);
        panel.appendChild(drawerHeader);

        // Tab 切换栏（仅渲染当前适配器 supported_abilities 支持的 Tab）
        var tabSpecs = [
            { key: "metadata", label: "元数据" },
            { key: "outline", label: "生成大纲" },
            { key: "rewrite_selection", label: "段落改写" },
            { key: "structure_check", label: "发布体检" },
            { key: "image_annotation", label: "插图注释" }
        ].filter(function (item) {
            return supportedAbilities.indexOf(item.key) !== -1;
        });
        if (tabSpecs.length === 0) {
            tabSpecs = [{ key: "metadata", label: "元数据" }];
        }
        activeTabKey = tabSpecs[0].key;

        var tabBar = document.createElement("div");
        tabBar.className = "cai-drawer-tabs";
        tabBar.setAttribute("role", "tablist");
        tabBar.setAttribute("aria-label", "AI 创作助手功能切换");
        var tabButtons = {};
        var tabPanels = {};
        panel.appendChild(tabBar);

        // Body
        var drawerBody = document.createElement("div");
        drawerBody.className = "cai-drawer-body";
        panel.appendChild(drawerBody);

        // AI 运行状态区（共享提示）
        var statusSection = document.createElement("div");
        statusSection.className = "cai-drawer-section";
        var statusBadge = document.createElement("span");
        statusBadge.className = "cai-badge " + (aiStatus.external_enabled ? "cai-badge--ok" : "cai-badge--warn");
        statusBadge.textContent = aiStatus.external_enabled
            ? ("外部模型：" + (aiStatus.channel_name || "默认渠道") + " / " + (aiStatus.model_name || ""))
            : "当前将走本地确定性兜底（零外发）";
        statusSection.appendChild(statusBadge);

        var matchReasonEl = document.createElement("p");
        matchReasonEl.className = "cai-note cai-note--block";
        matchReasonEl.textContent = defaultTpl.match_reason || "将自动匹配适用提示词模板。";
        statusSection.appendChild(matchReasonEl);
        var reasonEl = document.createElement("p");
        reasonEl.className = "cai-note cai-note--block";
        if (!aiStatus.external_enabled && aiStatus.reason) {
            reasonEl.textContent = aiStatus.reason;
        } else {
            reasonEl.hidden = true;
        }
        statusSection.appendChild(reasonEl);
        drawerBody.appendChild(statusSection);

        var workbenchQuickEntry = createWorkbenchQuickEntry(
            document,
            analyticsOperationsUrl
        );
        if (workbenchQuickEntry) {
            drawerBody.appendChild(workbenchQuickEntry);
        }

        function updateStatusSectionForTab(tabKey) {
            if (tabKey === "image_annotation") {
                statusBadge.className = "cai-badge " + (visionStatus.external_enabled ? "cai-badge--ok" : "cai-badge--warn");
                statusBadge.textContent = visionStatus.external_enabled
                    ? ("视觉模型：" + (visionStatus.channel_name || "默认视觉渠道") + " / " + (visionStatus.model_name || ""))
                    : "当前未开启视觉识图（将走本地占位）";
                matchReasonEl.textContent = "仅扫描当前编辑页正文积木中的已选图片；采纳回填仅更新本文块字段，绝不改动媒体库。";
                if (!visionStatus.external_enabled && visionStatus.reason) {
                    reasonEl.hidden = false;
                    reasonEl.textContent = visionStatus.reason;
                } else {
                    reasonEl.hidden = true;
                    reasonEl.textContent = "";
                }
                return;
            }
            statusBadge.className = "cai-badge " + (aiStatus.external_enabled ? "cai-badge--ok" : "cai-badge--warn");
            statusBadge.textContent = aiStatus.external_enabled
                ? ("外部模型：" + (aiStatus.channel_name || "默认渠道") + " / " + (aiStatus.model_name || ""))
                : "当前将走本地确定性兜底（零外发）";
            matchReasonEl.textContent = defaultTpl.match_reason || "将自动匹配适用提示词模板。";
            if (!aiStatus.external_enabled && aiStatus.reason) {
                reasonEl.hidden = false;
                reasonEl.textContent = aiStatus.reason;
            } else {
                reasonEl.hidden = true;
                reasonEl.textContent = "";
            }
        }

        tabSpecs.forEach(function (spec) {
            var tBtn = document.createElement("button");
            tBtn.type = "button";
            tBtn.className = "cai-drawer-tab";
            tBtn.setAttribute("role", "tab");
            tBtn.setAttribute("data-cai-tab", spec.key);
            tBtn.textContent = spec.label;
            tabButtons[spec.key] = tBtn;
            tabBar.appendChild(tBtn);

            var tPanel = document.createElement("div");
            tPanel.className = "cai-tab-panel";
            tPanel.setAttribute("role", "tabpanel");
            tPanel.setAttribute("data-cai-tabpanel", spec.key);
            tPanel.hidden = true;
            tabPanels[spec.key] = tPanel;
            drawerBody.appendChild(tPanel);
        });

        // ====================================================================
        // Tab 1: 元数据（完整保留第 1 期逻辑）
        // ====================================================================
        var metaPanel = tabPanels.metadata || document.createElement("div");
        var controlSection = document.createElement("div");
        controlSection.className = "cai-drawer-section";

        var tplField = document.createElement("div");
        tplField.className = "cai-field";
        var tplLabel = document.createElement("label");
        tplLabel.setAttribute("for", "cai-template-select");
        tplLabel.textContent = "提示词模板（可手动改选）";
        var tplSelect = document.createElement("select");
        tplSelect.id = "cai-template-select";
        tplSelect.className = "cai-select";
        var autoOpt = document.createElement("option");
        autoOpt.value = "";
        autoOpt.textContent = defaultTpl.template_key
            ? ("自动匹配：" + defaultTpl.name + " (v" + defaultTpl.version + ")")
            : "自动匹配 / 内置通用规则";
        tplSelect.appendChild(autoOpt);
        templates.forEach(function (tpl) {
            var opt = document.createElement("option");
            opt.value = tpl.template_key;
            opt.textContent = tpl.name + " (v" + tpl.version + ")";
            if (defaultTpl.template_key && tpl.template_key === defaultTpl.template_key) {
                opt.selected = true;
            }
            tplSelect.appendChild(opt);
        });
        tplField.appendChild(tplLabel);
        tplField.appendChild(tplSelect);
        controlSection.appendChild(tplField);

        var instrField = document.createElement("div");
        instrField.className = "cai-field";
        var instrLabel = document.createElement("label");
        instrLabel.setAttribute("for", "cai-user-instruction");
        instrLabel.textContent = "临时微调指令（可选，上限 300 字）";
        var instrInput = document.createElement("input");
        instrInput.id = "cai-user-instruction";
        instrInput.type = "text";
        instrInput.maxLength = 300;
        instrInput.className = "cai-input";
        instrInput.placeholder = "例如：标题不超过 22 字、偏机关公文风";
        instrField.appendChild(instrLabel);
        instrField.appendChild(instrInput);
        controlSection.appendChild(instrField);

        var allowNewWrap = document.createElement("label");
        allowNewWrap.className = "cai-field-check";
        var allowNewCheckbox = document.createElement("input");
        allowNewCheckbox.type = "checkbox";
        allowNewCheckbox.checked = false;
        var allowNewSpan = document.createElement("span");
        allowNewSpan.textContent = "允许 AI 建议新标签（默认仅采纳站内已有标签）";
        allowNewWrap.appendChild(allowNewCheckbox);
        allowNewWrap.appendChild(allowNewSpan);
        controlSection.appendChild(allowNewWrap);

        var generateBtn = document.createElement("button");
        generateBtn.type = "button";
        generateBtn.className = "button button-primary";
        generateBtn.textContent = "读取当前正文并生成";
        controlSection.appendChild(generateBtn);

        metaPanel.appendChild(controlSection);

        // 消息提示与建议预览容器
        var feedbackBox = document.createElement("div");
        feedbackBox.hidden = true;
        metaPanel.appendChild(feedbackBox);

        var resultsBox = document.createElement("div");
        resultsBox.className = "cai-results-stack";
        metaPanel.appendChild(resultsBox);

        // ====================================================================
        // Tab 2: 生成大纲 (outline)
        // ====================================================================
        var outlinePanel = tabPanels.outline || document.createElement("div");
        var outlineControl = document.createElement("div");
        outlineControl.className = "cai-drawer-section";

        var outlineStyleField = document.createElement("div");
        outlineStyleField.className = "cai-field";
        var outlineStyleLabel = document.createElement("label");
        outlineStyleLabel.setAttribute("for", "cai-outline-style");
        outlineStyleLabel.textContent = "写作结构风格";
        var outlineStyleSelect = document.createElement("select");
        outlineStyleSelect.id = "cai-outline-style";
        outlineStyleSelect.className = "cai-select";
        var outlineStyleDescMap = {};
        outlineStyles.forEach(function (st) {
            var opt = document.createElement("option");
            opt.value = st.id;
            opt.textContent = st.label;
            outlineStyleDescMap[st.id] = st.description || "";
            if (adapter.default_outline_style && st.id === adapter.default_outline_style) {
                opt.selected = true;
            }
            outlineStyleSelect.appendChild(opt);
        });
        var outlineStyleDesc = document.createElement("p");
        outlineStyleDesc.className = "cai-note";
        outlineStyleDesc.textContent = outlineStyleDescMap[outlineStyleSelect.value] || "";
        outlineStyleSelect.addEventListener("change", function () {
            outlineStyleDesc.textContent = outlineStyleDescMap[outlineStyleSelect.value] || "";
        });
        outlineStyleField.appendChild(outlineStyleLabel);
        outlineStyleField.appendChild(outlineStyleSelect);
        outlineStyleField.appendChild(outlineStyleDesc);
        outlineControl.appendChild(outlineStyleField);

        var outlineTopicField = document.createElement("div");
        outlineTopicField.className = "cai-field";
        var outlineTopicRow = document.createElement("div");
        outlineTopicRow.className = "cai-field-label-row";
        var outlineTopicLabel = document.createElement("label");
        outlineTopicLabel.setAttribute("for", "cai-outline-topic");
        outlineTopicLabel.textContent = "文章主题（必填）";
        var fillTitleBtn = document.createElement("button");
        fillTitleBtn.type = "button";
        fillTitleBtn.className = "button button-small button-secondary";
        fillTitleBtn.textContent = "从标题栏填入";
        outlineTopicRow.appendChild(outlineTopicLabel);
        outlineTopicRow.appendChild(fillTitleBtn);

        var outlineTopicInput = document.createElement("input");
        outlineTopicInput.id = "cai-outline-topic";
        outlineTopicInput.type = "text";
        outlineTopicInput.maxLength = 300;
        outlineTopicInput.className = "cai-input";
        outlineTopicInput.placeholder = "例如：PostgreSQL 18 并发锁排查实录";
        outlineTopicField.appendChild(outlineTopicRow);
        outlineTopicField.appendChild(outlineTopicInput);
        outlineControl.appendChild(outlineTopicField);

        var outlinePointsField = document.createElement("div");
        outlinePointsField.className = "cai-field";
        var outlinePointsLabel = document.createElement("label");
        outlinePointsLabel.setAttribute("for", "cai-outline-key-points");
        outlinePointsLabel.textContent = "零散要点与素材（可选，每行一条）";
        var outlinePointsInput = document.createElement("textarea");
        outlinePointsInput.id = "cai-outline-key-points";
        outlinePointsInput.rows = 4;
        outlinePointsInput.maxLength = 4000;
        outlinePointsInput.className = "cai-textarea";
        outlinePointsInput.placeholder = "例如：\n- 现象：发布瞬间报错\n- 根因：锁顺序不一致\n- 修复：按页 ID 升序加锁";
        outlinePointsField.appendChild(outlinePointsLabel);
        outlinePointsField.appendChild(outlinePointsInput);
        outlineControl.appendChild(outlinePointsField);

        var outlineInstrField = document.createElement("div");
        outlineInstrField.className = "cai-field";
        var outlineInstrLabel = document.createElement("label");
        outlineInstrLabel.setAttribute("for", "cai-outline-instruction");
        outlineInstrLabel.textContent = "临时微调指令（可选，上限 300 字）";
        var outlineInstrInput = document.createElement("input");
        outlineInstrInput.id = "cai-outline-instruction";
        outlineInstrInput.type = "text";
        outlineInstrInput.maxLength = 300;
        outlineInstrInput.className = "cai-input";
        outlineInstrInput.placeholder = "例如：控制为 4 个二级章节，重点突出排查命令";
        outlineInstrField.appendChild(outlineInstrLabel);
        outlineInstrField.appendChild(outlineInstrInput);
        outlineControl.appendChild(outlineInstrField);

        var outlineInsertMode = "markdown";
        if (adapter.supports_guide_steps) {
            var modeField = document.createElement("div");
            modeField.className = "cai-field";
            var modeLabel = document.createElement("label");
            modeLabel.textContent = "插入形态";
            var modeGroup = document.createElement("div");
            modeGroup.className = "cai-pill-group";
            var modeOptions = [
                { value: "markdown", label: "Markdown 整篇骨架" },
                { value: "guide_steps", label: "指南导读+步骤积木" }
            ];
            var modePills = [];
            modeOptions.forEach(function (opt, idx) {
                var pill = document.createElement("label");
                pill.className = "cai-pill-radio" + (idx === 0 ? " is-selected" : "");
                var radio = document.createElement("input");
                radio.type = "radio";
                radio.name = "cai-outline-insert-mode";
                radio.value = opt.value;
                radio.checked = idx === 0;
                radio.addEventListener("change", function () {
                    if (!radio.checked) return;
                    outlineInsertMode = opt.value;
                    modePills.forEach(function (p) { p.classList.remove("is-selected"); });
                    pill.classList.add("is-selected");
                });
                var span = document.createElement("span");
                span.textContent = opt.label;
                pill.appendChild(radio);
                pill.appendChild(span);
                modePills.push(pill);
                modeGroup.appendChild(pill);
            });
            modeField.appendChild(modeLabel);
            modeField.appendChild(modeGroup);
            outlineControl.appendChild(modeField);
        }

        var outlineGenBtn = document.createElement("button");
        outlineGenBtn.type = "button";
        outlineGenBtn.className = "button button-primary";
        outlineGenBtn.textContent = "生成文章大纲";
        outlineControl.appendChild(outlineGenBtn);
        outlinePanel.appendChild(outlineControl);

        var outlineFeedbackBox = document.createElement("div");
        outlineFeedbackBox.hidden = true;
        outlinePanel.appendChild(outlineFeedbackBox);

        var outlineResultsBox = document.createElement("div");
        outlineResultsBox.className = "cai-results-stack";
        outlinePanel.appendChild(outlineResultsBox);

        // ====================================================================
        // Tab 3: 段落改写 (rewrite_selection)
        // ====================================================================
        var rewritePanel = tabPanels.rewrite_selection || document.createElement("div");
        var rewriteControl = document.createElement("div");
        rewriteControl.className = "cai-drawer-section";

        var rewriteSourceField = document.createElement("div");
        rewriteSourceField.className = "cai-field";
        var rewriteSourceLabelRow = document.createElement("div");
        rewriteSourceLabelRow.className = "cai-field-label-row";
        var rewriteSourceLabel = document.createElement("label");
        rewriteSourceLabel.setAttribute("for", "cai-rewrite-source-text");
        rewriteSourceLabel.textContent = "待改写文本来源";
        var readSelBtn = document.createElement("button");
        readSelBtn.type = "button";
        readSelBtn.className = "button button-small button-secondary";
        readSelBtn.textContent = "读取当前 Vditor 选区";
        rewriteSourceLabelRow.appendChild(rewriteSourceLabel);
        rewriteSourceLabelRow.appendChild(readSelBtn);
        rewriteSourceField.appendChild(rewriteSourceLabelRow);

        var blockPickerRow = document.createElement("div");
        blockPickerRow.className = "cai-input-row";
        var blockSelect = document.createElement("select");
        blockSelect.id = "cai-rewrite-block-select";
        blockSelect.className = "cai-select";
        blockSelect.setAttribute("aria-label", "选择正文中的某个 Markdown 块");
        var loadBlockBtn = document.createElement("button");
        loadBlockBtn.type = "button";
        loadBlockBtn.className = "button button-small button-secondary";
        loadBlockBtn.textContent = "载入整块";
        blockPickerRow.appendChild(blockSelect);
        blockPickerRow.appendChild(loadBlockBtn);
        rewriteSourceField.appendChild(blockPickerRow);

        var rewriteSourceStatus = document.createElement("p");
        rewriteSourceStatus.className = "cai-note";
        rewriteSourceStatus.textContent = "可先在编辑器中划选一段文字后点击「读取当前 Vditor 选区」，或从上方下拉选择一个 Markdown 块载入。";
        rewriteSourceField.appendChild(rewriteSourceStatus);

        var rewriteSourceTextarea = document.createElement("textarea");
        rewriteSourceTextarea.id = "cai-rewrite-source-text";
        rewriteSourceTextarea.rows = 5;
        rewriteSourceTextarea.maxLength = 12000;
        rewriteSourceTextarea.className = "cai-textarea";
        rewriteSourceTextarea.placeholder = "在此读取、粘贴或微调需要改写的 Markdown 段落（单次上限 12,000 字）";
        rewriteSourceField.appendChild(rewriteSourceTextarea);
        rewriteControl.appendChild(rewriteSourceField);

        var rewriteActionField = document.createElement("div");
        rewriteActionField.className = "cai-field";
        var rewriteActionLabel = document.createElement("label");
        rewriteActionLabel.textContent = "改写目标动作";
        var rewriteActionGroup = document.createElement("div");
        rewriteActionGroup.className = "cai-pill-group";
        var rewriteActionDesc = document.createElement("p");
        rewriteActionDesc.className = "cai-note";
        var selectedRewriteAction = rewriteActions.length > 0 ? rewriteActions[0].id : "polish";
        var actionPills = [];
        rewriteActions.forEach(function (act, idx) {
            var pill = document.createElement("label");
            pill.className = "cai-pill-radio" + (idx === 0 ? " is-selected" : "");
            var radio = document.createElement("input");
            radio.type = "radio";
            radio.name = "cai-rewrite-action";
            radio.value = act.id;
            radio.checked = idx === 0;
            if (idx === 0) {
                rewriteActionDesc.textContent = act.description || "";
            }
            radio.addEventListener("change", function () {
                if (!radio.checked) return;
                selectedRewriteAction = act.id;
                rewriteActionDesc.textContent = act.description || "";
                actionPills.forEach(function (p) { p.classList.remove("is-selected"); });
                pill.classList.add("is-selected");
            });
            var span = document.createElement("span");
            span.textContent = act.label;
            pill.appendChild(radio);
            pill.appendChild(span);
            actionPills.push(pill);
            rewriteActionGroup.appendChild(pill);
        });
        rewriteActionField.appendChild(rewriteActionLabel);
        rewriteActionField.appendChild(rewriteActionGroup);
        rewriteActionField.appendChild(rewriteActionDesc);
        rewriteControl.appendChild(rewriteActionField);

        var rewriteInstrField = document.createElement("div");
        rewriteInstrField.className = "cai-field";
        var rewriteInstrLabel = document.createElement("label");
        rewriteInstrLabel.setAttribute("for", "cai-rewrite-instruction");
        rewriteInstrLabel.textContent = "可选微调指令（上限 300 字）";
        var rewriteInstrInput = document.createElement("input");
        rewriteInstrInput.id = "cai-rewrite-instruction";
        rewriteInstrInput.type = "text";
        rewriteInstrInput.maxLength = 300;
        rewriteInstrInput.className = "cai-input";
        rewriteInstrInput.placeholder = "例如：保留 PostgreSQL 等专有名词，句子再紧凑些";
        rewriteInstrField.appendChild(rewriteInstrLabel);
        rewriteInstrField.appendChild(rewriteInstrInput);
        rewriteControl.appendChild(rewriteInstrField);

        var rewriteGenBtn = document.createElement("button");
        rewriteGenBtn.type = "button";
        rewriteGenBtn.className = "button button-primary";
        rewriteGenBtn.textContent = "生成改写对照";
        rewriteControl.appendChild(rewriteGenBtn);
        rewritePanel.appendChild(rewriteControl);

        var rewriteFeedbackBox = document.createElement("div");
        rewriteFeedbackBox.hidden = true;
        rewritePanel.appendChild(rewriteFeedbackBox);

        var rewriteResultsBox = document.createElement("div");
        rewriteResultsBox.className = "cai-results-stack";
        rewritePanel.appendChild(rewriteResultsBox);

        // ====================================================================
        // Tab 4: 发布体检 (structure_check)
        // ====================================================================
        var checkPanel = tabPanels.structure_check || document.createElement("div");
        var checkControl = document.createElement("div");
        checkControl.className = "cai-drawer-section";

        var aiReviewWrap = document.createElement("label");
        aiReviewWrap.className = "cai-field-check";
        var aiReviewCheckbox = document.createElement("input");
        aiReviewCheckbox.type = "checkbox";
        aiReviewCheckbox.checked = false;
        var aiReviewSpan = document.createElement("span");
        aiReviewSpan.textContent = "同时附带 AI 深度逻辑与可读性审读（需站点 AI 已开启）";
        aiReviewWrap.appendChild(aiReviewCheckbox);
        aiReviewWrap.appendChild(aiReviewSpan);
        checkControl.appendChild(aiReviewWrap);

        var checkHint = document.createElement("p");
        checkHint.className = "cai-note";
        checkHint.textContent = "默认执行毫秒级零成本本地体检（标题、简介、标签、封面、正文篇幅、标题层级、空章节、长段落、未完成占位词、学习材料排版及页面专属门禁预检）。";
        checkControl.appendChild(checkHint);

        var checkBtnRow = document.createElement("div");
        checkBtnRow.className = "cai-button-row cai-note--block";
        var runCheckBtn = document.createElement("button");
        runCheckBtn.type = "button";
        runCheckBtn.className = "button button-primary";
        runCheckBtn.textContent = "开始发布前体检";
        checkBtnRow.appendChild(runCheckBtn);
        checkControl.appendChild(checkBtnRow);
        checkPanel.appendChild(checkControl);

        var checkFeedbackBox = document.createElement("div");
        checkFeedbackBox.hidden = true;
        checkPanel.appendChild(checkFeedbackBox);

        var checkResultsBox = document.createElement("div");
        checkResultsBox.className = "cai-results-stack";
        checkPanel.appendChild(checkResultsBox);

        // ====================================================================
        // Tab 5: 插图注释 (image_annotation)
        // ====================================================================
        var imagePanel = tabPanels.image_annotation || document.createElement("div");
        var imageControl = document.createElement("div");
        imageControl.className = "cai-drawer-section";
        var imageControlHead = document.createElement("div");
        imageControlHead.className = "cai-field-label-row";
        var imageSummaryText = document.createElement("span");
        imageSummaryText.className = "cai-note";
        imageSummaryText.textContent = "自动识别正文中 image / media_text / step 积木的已选图片与前后各 300 字上下文。";
        var rescanImagesBtn = document.createElement("button");
        rescanImagesBtn.type = "button";
        rescanImagesBtn.className = "button button-small button-secondary";
        rescanImagesBtn.textContent = "重新扫描正文插图";
        imageControlHead.appendChild(imageSummaryText);
        imageControlHead.appendChild(rescanImagesBtn);
        imageControl.appendChild(imageControlHead);
        imagePanel.appendChild(imageControl);

        var imageListBox = document.createElement("div");
        imageListBox.className = "cai-results-stack";
        imagePanel.appendChild(imageListBox);

        // ====================================================================
        // Footer（按当前激活 Tab 切换操作区）
        // ====================================================================
        var drawerFooter = document.createElement("div");
        drawerFooter.className = "cai-drawer-footer";
        var footerNote = document.createElement("p");
        footerNote.className = "cai-note";
        footerNote.textContent = "采纳回填仅修改当前编辑界面，不会自动保存或发布；请核对后手动点击保存草稿或发布。";
        drawerFooter.appendChild(footerNote);

        // Tab 1 Footer actions
        var footerActions = document.createElement("div");
        footerActions.className = "cai-drawer-footer-actions";
        var applyBtn = document.createElement("button");
        applyBtn.type = "button";
        applyBtn.className = "button button-primary";
        applyBtn.disabled = true;
        applyBtn.textContent = "采纳回填";

        var undoBtn = document.createElement("button");
        undoBtn.type = "button";
        undoBtn.className = "button button-secondary";
        undoBtn.disabled = true;
        undoBtn.textContent = "撤销本次回填";

        footerActions.appendChild(applyBtn);
        footerActions.appendChild(undoBtn);
        drawerFooter.appendChild(footerActions);

        // Tab 2 Footer actions (Outline)
        var outlineFooterActions = document.createElement("div");
        outlineFooterActions.className = "cai-drawer-footer-actions";
        outlineFooterActions.hidden = true;
        var outlineInsertBtn = document.createElement("button");
        outlineInsertBtn.type = "button";
        outlineInsertBtn.className = "button button-primary";
        outlineInsertBtn.disabled = true;
        outlineInsertBtn.textContent = "插入到正文末尾";
        var outlineUndoBtn = document.createElement("button");
        outlineUndoBtn.type = "button";
        outlineUndoBtn.className = "button button-secondary";
        outlineUndoBtn.disabled = true;
        outlineUndoBtn.textContent = "撤销本次插入";
        outlineFooterActions.appendChild(outlineInsertBtn);
        outlineFooterActions.appendChild(outlineUndoBtn);
        drawerFooter.appendChild(outlineFooterActions);

        // Tab 3 Footer actions (Rewrite)
        var rewriteFooterActions = document.createElement("div");
        rewriteFooterActions.className = "cai-drawer-footer-actions";
        rewriteFooterActions.hidden = true;
        var rewriteApplyBtn = document.createElement("button");
        rewriteApplyBtn.type = "button";
        rewriteApplyBtn.className = "button button-primary";
        rewriteApplyBtn.disabled = true;
        rewriteApplyBtn.textContent = "确认替换当前文本";
        var rewriteUndoBtn = document.createElement("button");
        rewriteUndoBtn.type = "button";
        rewriteUndoBtn.className = "button button-secondary";
        rewriteUndoBtn.disabled = true;
        rewriteUndoBtn.textContent = "撤销本次替换";
        rewriteFooterActions.appendChild(rewriteApplyBtn);
        rewriteFooterActions.appendChild(rewriteUndoBtn);
        drawerFooter.appendChild(rewriteFooterActions);

        panel.appendChild(drawerFooter);

        document.body.appendChild(backdrop);

        var locateToast = document.createElement("div");
        locateToast.className = "cai-locate-toast";
        locateToast.setAttribute("role", "status");
        locateToast.setAttribute("aria-live", "polite");
        locateToast.hidden = true;
        document.body.appendChild(locateToast);

        function clearLocateToast() {
            if (locateToastTimer) {
                clearTimeout(locateToastTimer);
                locateToastTimer = null;
            }
            locateToast.hidden = true;
            locateToast.textContent = "";
        }

        function showLocateToast(message) {
            if (!message) {
                clearLocateToast();
                return;
            }
            if (locateToastTimer) {
                clearTimeout(locateToastTimer);
            }
            locateToast.textContent = String(message);
            locateToast.hidden = false;
            locateToastTimer = setTimeout(function () {
                locateToast.hidden = true;
                locateToast.textContent = "";
                locateToastTimer = null;
            }, 5000);
        }

        function refreshBlockPickerOptions() {
            var prevVal = blockSelect.value;
            clearContainer(blockSelect);
            var mdBlocks = listLiveMarkdownBlocks(bodyFieldName);
            if (mdBlocks.length === 0) {
                var emptyOpt = document.createElement("option");
                emptyOpt.value = "";
                emptyOpt.textContent = "当前正文暂无 Markdown 积木";
                blockSelect.appendChild(emptyOpt);
                loadBlockBtn.disabled = true;
                return;
            }
            loadBlockBtn.disabled = false;
            var hintOpt = document.createElement("option");
            hintOpt.value = "";
            hintOpt.textContent = "选择正文中的某个 Markdown 块（共 " + mdBlocks.length + " 块）";
            blockSelect.appendChild(hintOpt);
            mdBlocks.forEach(function (blk, seqIdx) {
                var opt = document.createElement("option");
                opt.value = blk.id;
                var snippet = String(blk.text || "").replace(/\s+/g, " ").trim();
                if (snippet.length > 28) snippet = snippet.slice(0, 28) + "…";
                opt.textContent = "Markdown 块 #" + (seqIdx + 1) + (snippet ? (" · " + snippet) : " · （空块）");
                if (prevVal && prevVal === blk.id) opt.selected = true;
                blockSelect.appendChild(opt);
            });
        }

        function syncTopicFromTitleIfEmpty() {
            var titleEl = document.querySelector('#id_title, [name="title"]');
            if (titleEl && !String(outlineTopicInput.value || "").trim() && String(titleEl.value || "").trim()) {
                outlineTopicInput.value = String(titleEl.value || "").trim().slice(0, 300);
            }
        }

        function switchTab(nextKey) {
            if (!tabPanels[nextKey]) return;
            activeTabKey = nextKey;
            Object.keys(tabButtons).forEach(function (k) {
                var active = k === nextKey;
                tabButtons[k].classList.toggle("is-active", active);
                tabButtons[k].setAttribute("aria-selected", active ? "true" : "false");
                tabPanels[k].hidden = !active;
            });
            footerActions.hidden = nextKey !== "metadata";
            outlineFooterActions.hidden = nextKey !== "outline";
            rewriteFooterActions.hidden = nextKey !== "rewrite_selection";

            if (nextKey === "metadata") {
                footerNote.textContent = "采纳回填仅修改当前编辑界面，不会自动保存或发布；请核对后手动点击保存草稿或发布。";
            } else if (nextKey === "outline") {
                footerNote.textContent = "大纲插入将安全追加到正文末尾，绝不覆盖已有积木；请核对后手动保存。";
                syncTopicFromTitleIfEmpty();
            } else if (nextKey === "rewrite_selection") {
                footerNote.textContent = "确认替换仅更新所选片段或单个 Markdown 块，绝不破坏相邻积木。";
                refreshBlockPickerOptions();
            } else if (nextKey === "structure_check") {
                footerNote.textContent = "体检仅作参考，不阻断也不替代系统发布校验。";
                if (typeof verifyStructureCheckFreshness === "function" && structureCheckState.hasResult) {
                    verifyStructureCheckFreshness();
                }
            } else if (nextKey === "image_annotation") {
                footerNote.textContent = "插图回填仅更新本文 StreamField 图片块内的图注或 Alt，绝不修改全站共享媒体库。";
                renderImageBlocksScanner();
            }
            updateStatusSectionForTab(nextKey);
        }

        Object.keys(tabButtons).forEach(function (k) {
            tabButtons[k].addEventListener("click", function () {
                switchTab(k);
            });
        });
        switchTab(activeTabKey);

        function openDrawer() {
            clearLocateToast();
            backdrop.classList.add("is-open");
            backdrop.setAttribute("aria-hidden", "false");
            if (activeTabKey === "outline") {
                syncTopicFromTitleIfEmpty();
            } else if (activeTabKey === "rewrite_selection") {
                refreshBlockPickerOptions();
            } else if (activeTabKey === "structure_check") {
                if (typeof verifyStructureCheckFreshness === "function" && structureCheckState.hasResult) {
                    verifyStructureCheckFreshness();
                }
            } else if (activeTabKey === "image_annotation") {
                renderImageBlocksScanner();
            }
            closeBtn.focus();
        }

        function closeDrawer(options) {
            backdrop.classList.remove("is-open");
            backdrop.setAttribute("aria-hidden", "true");
            var shouldRestoreFocus = !(options && options.restoreFocus === false);
            if (shouldRestoreFocus) {
                triggerBtn.focus();
            }
        }

        function setFeedback(text, tone) {
            setBoxFeedback(feedbackBox, text, tone);
        }

        function clearResults() {
            clearContainer(resultsBox);
        }

        function renderSuggestions(data, genOpts) {
            clearResults();
            lastResponse = data;
            var suggestions = data.suggestions || {};
            var targetFields = adapter.target_fields || [];
            var warnings = Array.isArray(data.warnings) ? data.warnings : [];

            if (data.template && data.template.match_reason) {
                matchReasonEl.textContent = data.template.match_reason;
            }

            if (warnings.length > 0) {
                var warnCard = document.createElement("div");
                warnCard.className = "cai-banner cai-banner--warn";
                warnCard.textContent = warnings.join(" ");
                resultsBox.appendChild(warnCard);
            }

            var rt = data.runtime || {};
            var metaLine = document.createElement("div");
            metaLine.className = "cai-note";
            metaLine.textContent =
                "生成来源：" + (data.source === "ai" ? "外部模型" : "本地确定性提取") +
                (rt.channel_name ? (" · 渠道：" + rt.channel_name) : "") +
                (rt.model_name ? (" / " + rt.model_name) : "") +
                (rt.latency_ms ? (" · 耗时 " + rt.latency_ms + " ms") : "");
            resultsBox.appendChild(metaLine);

            targetFields.forEach(function (spec) {
                var fname = spec.field_name;
                var val = suggestions[fname];
                var card = document.createElement("div");
                card.className = "cai-field-card";
                card.setAttribute("data-cai-field-card", fname);

                var head = document.createElement("div");
                head.className = "cai-field-card-head";
                var checkLabel = document.createElement("label");
                checkLabel.className = "cai-field-check-label";

                if (fname === "tags" || spec.kind === "tags") {
                    var matchedTags = Array.isArray(data.matched_tags) ? data.matched_tags : [];
                    var newTags = Array.isArray(data.suggested_new_tags) ? data.suggested_new_tags : [];
                    var allowNewForResponse = genOpts && typeof genOpts.allowNewTags === "boolean"
                        ? genOpts.allowNewTags
                        : Boolean(allowNewCheckbox.checked);
                    var adoptableSet = {};
                    if (hasMetadataPolicy && Array.isArray(val)) {
                        val.forEach(function (tagName) {
                            var clean = String(tagName || "").trim();
                            if (clean) adoptableSet[clean] = true;
                        });
                    }
                    var tagsCheckbox = document.createElement("input");
                    tagsCheckbox.type = "checkbox";
                    tagsCheckbox.setAttribute("data-cai-adopt-field", fname);
                    tagsCheckbox.checked = matchedTags.length > 0;
                    var tagChildCheckboxes = [];
                    function syncTagsMasterState() {
                        if (!hasMetadataPolicy) return;
                        var hasAnyAdoptable = false;
                        var hasAnyChecked = false;
                        tagChildCheckboxes.forEach(function (itemCb) {
                            if (!itemCb.disabled) {
                                hasAnyAdoptable = true;
                                if (itemCb.checked) hasAnyChecked = true;
                            }
                        });
                        tagsCheckbox.disabled = !hasAnyAdoptable;
                        tagsCheckbox.checked = hasAnyChecked;
                    }
                    checkLabel.appendChild(tagsCheckbox);
                    var tTitle = document.createElement("span");
                    tTitle.textContent = spec.label || "标签";
                    checkLabel.appendChild(tTitle);
                    head.appendChild(checkLabel);
                    card.appendChild(head);

                    // 组 1：站内已有规范标签（默认勾选）
                    var gMatched = document.createElement("div");
                    gMatched.className = "cai-tag-group";
                    var gMatchedTitle = document.createElement("div");
                    gMatchedTitle.className = "cai-tag-group-title";
                    gMatchedTitle.textContent = "站内已有规范标签（默认勾选）";
                    gMatched.appendChild(gMatchedTitle);
                    var matchedWrap = document.createElement("div");
                    matchedWrap.className = "cai-tag-list";
                    if (matchedTags.length === 0) {
                        var noneM = document.createElement("span");
                        noneM.className = "cai-note";
                        noneM.textContent = "未命中站内已有标签。";
                        matchedWrap.appendChild(noneM);
                    } else {
                        matchedTags.forEach(function (tagName) {
                            var cleanTag = String(tagName || "").trim();
                            if (!cleanTag) return;
                            var lbl = document.createElement("label");
                            lbl.className = "cai-tag-option";
                            var cb = document.createElement("input");
                            cb.type = "checkbox";
                            var canAdoptMatched = !hasMetadataPolicy || Object.prototype.hasOwnProperty.call(adoptableSet, cleanTag);
                            cb.checked = canAdoptMatched;
                            cb.disabled = hasMetadataPolicy && !canAdoptMatched;
                            cb.value = cleanTag;
                            cb.setAttribute("data-cai-tag-item", "matched");
                            if (hasMetadataPolicy) {
                                cb.addEventListener("change", syncTagsMasterState);
                                tagChildCheckboxes.push(cb);
                            }
                            var sp = document.createElement("span");
                            sp.textContent = cleanTag;
                            lbl.appendChild(cb);
                            lbl.appendChild(sp);
                            matchedWrap.appendChild(lbl);
                        });
                    }
                    gMatched.appendChild(matchedWrap);
                    card.appendChild(gMatched);

                    // 组 2：AI 建议新词（默认不勾选，可按需手动勾选）
                    var gNew = document.createElement("div");
                    gNew.className = "cai-tag-group";
                    var gNewTitle = document.createElement("div");
                    gNewTitle.className = "cai-tag-group-title";
                    gNewTitle.textContent = hasMetadataPolicy && !allowNewForResponse
                        ? "AI 建议新词（当前未开启新标签开关，仅供参考不可采纳）"
                        : "AI 建议新词（默认不勾选，可按需手动勾选）";
                    gNew.appendChild(gNewTitle);
                    var newWrap = document.createElement("div");
                    newWrap.className = "cai-tag-list";
                    if (newTags.length === 0) {
                        var noneN = document.createElement("span");
                        noneN.className = "cai-note";
                        noneN.textContent = "无额外建议新词。";
                        newWrap.appendChild(noneN);
                    } else {
                        newTags.forEach(function (tagName) {
                            var cleanTag = String(tagName || "").trim();
                            if (!cleanTag) return;
                            var lbl = document.createElement("label");
                            lbl.className = "cai-tag-option cai-tag-option--new";
                            var cb = document.createElement("input");
                            cb.type = "checkbox";
                            cb.checked = false;
                            var canAdoptNew = !hasMetadataPolicy ||
                                (allowNewForResponse && Object.prototype.hasOwnProperty.call(adoptableSet, cleanTag));
                            cb.disabled = hasMetadataPolicy && !canAdoptNew;
                            cb.value = cleanTag;
                            cb.setAttribute("data-cai-tag-item", "new");
                            if (hasMetadataPolicy) {
                                cb.addEventListener("change", syncTagsMasterState);
                                tagChildCheckboxes.push(cb);
                            }
                            var sp = document.createElement("span");
                            sp.textContent = cleanTag;
                            lbl.appendChild(cb);
                            lbl.appendChild(sp);
                            newWrap.appendChild(lbl);
                        });
                    }
                    syncTagsMasterState();
                    gNew.appendChild(newWrap);
                    card.appendChild(gNew);
                    resultsBox.appendChild(card);
                    return;
                }

                if (spec.kind === "streamfield_single_markdown" && spec.overwrite_policy === "insert_when_empty_else_preview") {
                    var isEmpty = isStreamFieldEmpty(fname);
                    var hasValidStreamVal = val !== undefined && val !== null && String(val).trim() !== "";
                    var sfCheckbox = document.createElement("input");
                    sfCheckbox.type = "checkbox";
                    sfCheckbox.setAttribute("data-cai-adopt-field", fname);
                    sfCheckbox.checked = isEmpty && (hasMetadataPolicy ? hasValidStreamVal : Boolean(val));
                    sfCheckbox.disabled = !isEmpty || !(hasMetadataPolicy ? hasValidStreamVal : Boolean(val));
                    checkLabel.appendChild(sfCheckbox);
                    var sfTitle = document.createElement("span");
                    sfTitle.textContent = spec.label || fname;
                    checkLabel.appendChild(sfTitle);
                    head.appendChild(checkLabel);

                    var copySfBtn = document.createElement("button");
                    copySfBtn.type = "button";
                    copySfBtn.className = "button button-small button-secondary";
                    copySfBtn.textContent = "复制";
                    if (hasMetadataPolicy && !hasValidStreamVal) {
                        copySfBtn.disabled = true;
                    }
                    copySfBtn.addEventListener("click", function () {
                        if (hasMetadataPolicy && !hasValidStreamVal) return;
                        copyTextToClipboard(String(val || ""), copySfBtn);
                    });
                    head.appendChild(copySfBtn);
                    card.appendChild(head);

                    var policyHint = document.createElement("div");
                    if (hasMetadataPolicy && !hasValidStreamVal) {
                        policyHint.className = "cai-banner cai-banner--warn";
                        policyHint.textContent = "本次未生成通过校验的有效简介，已禁用复制与采纳；请重试或手动编写。";
                    } else {
                        policyHint.className = isEmpty ? "cai-note" : "cai-banner cai-banner--warn";
                        policyHint.textContent = isEmpty
                            ? "当前简介为空，勾选采纳后将自动新增 Markdown 简介块。"
                            : "文章简介已有内容，为防误覆盖不会自动替换，可点击「复制」按钮手动粘贴。";
                    }
                    card.appendChild(policyHint);

                    var sfPre = document.createElement("pre");
                    sfPre.className = "cai-preview-text";
                    sfPre.textContent = hasMetadataPolicy && !hasValidStreamVal
                        ? "（未生成有效简介，请重试或手动编写）"
                        : String(val || "（无建议内容）");
                    card.appendChild(sfPre);
                    resultsBox.appendChild(card);
                    return;
                }

                // 普通字段：text / textarea / choice / integer
                var hasOrdinaryVal = val !== undefined && val !== null && String(val).trim() !== "";
                var cb = document.createElement("input");
                cb.type = "checkbox";
                cb.setAttribute("data-cai-adopt-field", fname);
                cb.checked = hasOrdinaryVal;
                if (hasMetadataPolicy && !hasOrdinaryVal) {
                    cb.disabled = true;
                }
                checkLabel.appendChild(cb);
                var titleSpan = document.createElement("span");
                titleSpan.textContent = spec.label || fname;
                checkLabel.appendChild(titleSpan);
                head.appendChild(checkLabel);

                var copyBtn = document.createElement("button");
                copyBtn.type = "button";
                copyBtn.className = "button button-small button-secondary";
                copyBtn.textContent = "一键复制";
                if (hasMetadataPolicy && !hasOrdinaryVal) {
                    copyBtn.disabled = true;
                }
                copyBtn.addEventListener("click", function () {
                    if (hasMetadataPolicy && !hasOrdinaryVal) return;
                    copyTextToClipboard(String(val !== undefined && val !== null ? val : ""), copyBtn);
                });
                head.appendChild(copyBtn);
                card.appendChild(head);

                var previewEl = document.createElement("pre");
                previewEl.className = "cai-preview-text";
                if (spec.kind === "choice") {
                    previewEl.textContent = formatChoiceLabel(spec, val);
                } else {
                    previewEl.textContent = (hasMetadataPolicy ? hasOrdinaryVal : (val !== undefined && val !== null))
                        ? String(val)
                        : "（无建议内容）";
                }
                card.appendChild(previewEl);
                resultsBox.appendChild(card);
            });

            applyBtn.disabled = false;
        }

        function handleGenerate() {
            if (!generateUrl) return;
            var blocks = collectMetadataSourceBlocks(adapter.source_fields, metadataBlockFields);
            if (!blocks || blocks.length === 0) {
                setFeedback(
                    hasMetadataPolicy
                        ? "当前编辑器正文没有可用于生成元数据的合规文本内容（已忽略图片、嵌入等非正文积木），请先补充正文后再试。"
                        : "当前编辑器正文积木为空，请先输入正文内容后再生成 AI 建议。",
                    "warn"
                );
                return;
            }

            generateBtn.disabled = true;
            applyBtn.disabled = true;
            setFeedback("正在提取正文摘要并生成元数据建议…", "ok");

            var requestedAllowNewTags = Boolean(allowNewCheckbox.checked);
            var payload = Object.assign(buildBasePayload(), {
                template_key: tplSelect.value || "",
                user_instruction: (instrInput.value || "").trim(),
                allow_new_tags: requestedAllowNewTags,
                allow_external_ai: true,
                blocks: blocks
            });

            postJson(generateUrl, payload).then(function (res) {
                if (!res.httpOk || !res.data || !res.data.ok) {
                    setFeedback((res.data && res.data.error) || "生成建议失败，请稍后重试。", "danger");
                    return;
                }
                setFeedback("", "");
                renderSuggestions(res.data, { allowNewTags: requestedAllowNewTags });
            }).catch(function () {
                setFeedback("请求 AI 助手接口失败，请检查网络连接与登录状态。", "danger");
            }).finally(function () {
                generateBtn.disabled = false;
            });
        }

        function handleApplyBackfill() {
            if (!lastResponse || !lastResponse.suggestions) return;
            var suggestions = lastResponse.suggestions;
            var targetFields = adapter.target_fields || [];
            var snapshotItems = [];
            var appliedCount = 0;
            var skippedNonEmptyStreamFields = [];
            var skippedEmptyTagFields = [];

            targetFields.forEach(function (spec) {
                var fname = spec.field_name;
                var adoptCb = resultsBox.querySelector('input[data-cai-adopt-field="' + fname + '"]');
                var isInsertWhenEmptyStreamField =
                    spec.kind === "streamfield_single_markdown" &&
                    spec.overwrite_policy === "insert_when_empty_else_preview";
                var rawSuggestedVal = suggestions[fname];
                var hasNonEmptySuggestion =
                    rawSuggestedVal !== undefined &&
                    rawSuggestedVal !== null &&
                    String(rawSuggestedVal).trim() !== "";

                if (isInsertWhenEmptyStreamField && hasNonEmptySuggestion && !isStreamFieldEmpty(fname)) {
                    // 非空简介块绝不静默跳过：记录跳过项以便在反馈条中明确引导手动复制粘贴
                    if (adoptCb) {
                        adoptCb.checked = false;
                        adoptCb.disabled = true;
                    }
                    skippedNonEmptyStreamFields.push({
                        fieldName: fname,
                        label: spec.label || fname
                    });
                    return;
                }
                if (!adoptCb || !adoptCb.checked || adoptCb.disabled) return;

                if (fname === "tags" || spec.kind === "tags") {
                    var tagEl = findFieldElement(spec);
                    if (!tagEl) return;
                    var card = resultsBox.querySelector('[data-cai-field-card="' + fname + '"]');
                    var selectedTags = [];
                    if (hasMetadataPolicy) {
                        var adoptableList = Array.isArray(suggestions[fname]) ? suggestions[fname] : [];
                        var checkedMap = {};
                        if (card) {
                            card.querySelectorAll('input[data-cai-tag-item]:checked').forEach(function (cb) {
                                if (!cb.disabled && cb.value) {
                                    checkedMap[String(cb.value).trim()] = true;
                                }
                            });
                        }
                        var seenSelected = {};
                        adoptableList.forEach(function (tagName) {
                            var clean = String(tagName || "").trim();
                            if (
                                clean &&
                                Object.prototype.hasOwnProperty.call(checkedMap, clean) &&
                                !Object.prototype.hasOwnProperty.call(seenSelected, clean)
                            ) {
                                seenSelected[clean] = true;
                                selectedTags.push(clean);
                            }
                        });
                        if (selectedTags.length === 0) {
                            skippedEmptyTagFields.push(spec.label || fname);
                            return;
                        }
                    } else {
                        if (card) {
                            card.querySelectorAll('input[data-cai-tag-item]:checked').forEach(function (cb) {
                                if (cb.value) selectedTags.push(cb.value);
                            });
                        }
                    }
                    var beforeTags = readTagsFromInput(tagEl);
                    var beforeRawValue = String(tagEl.value || "");
                    writeTagsToInput(tagEl, selectedTags);
                    var appliedTags = readTagsFromInput(tagEl);
                    snapshotItems.push({
                        kind: "tags",
                        fieldName: fname,
                        label: spec.label || fname,
                        el: tagEl,
                        before: beforeTags,
                        beforeRawValue: beforeRawValue,
                        applied: appliedTags
                    });
                    appliedCount += 1;
                    return;
                }

                if (spec.kind === "streamfield_single_markdown") {
                    if (!isStreamFieldEmpty(fname)) {
                        skippedNonEmptyStreamFields.push({
                            fieldName: fname,
                            label: spec.label || fname
                        });
                        return;
                    }
                    var rootBlock = getStreamFieldRootBlock(fname);
                    var mdText = String(suggestions[fname] || "").trim();
                    if (!rootBlock || !mdText) return;
                    var beforeState = cloneJsonValue(rootBlock.getState() || []);
                    var child = rootBlock.insert({ type: "markdown", value: mdText }, 0, { animate: true, focus: false });
                    if (child && child.element) {
                        var ta = child.element.querySelector("textarea");
                        if (ta) {
                            ta.dispatchEvent(new Event("input", { bubbles: true }));
                            ta.dispatchEvent(new Event("change", { bubbles: true }));
                        }
                    }
                    snapshotItems.push({
                        kind: "streamfield",
                        fieldName: fname,
                        label: spec.label || fname,
                        rootBlock: rootBlock,
                        before: beforeState,
                        applied: readStreamFieldComparableState(fname, rootBlock)
                    });
                    appliedCount += 1;
                    return;
                }

                var targetEl = findFieldElement(spec);
                if (!targetEl) return;
                var nextVal = suggestions[fname];
                if (nextVal === undefined || nextVal === null) return;
                var titleSyncRes = null;
                if (fname === "title") {
                    titleSyncRes = applyTitleWithOptionalSlugSync(targetEl, nextVal, routeCtx.mode === "create");
                } else {
                    var beforeOther = String(targetEl.value !== undefined && targetEl.value !== null ? targetEl.value : "");
                    targetEl.value = String(nextVal);
                    targetEl.dispatchEvent(new Event("input", { bubbles: true }));
                    targetEl.dispatchEvent(new Event("change", { bubbles: true }));
                    titleSyncRes = {
                        before: beforeOther,
                        applied: String(targetEl.value !== undefined && targetEl.value !== null ? targetEl.value : ""),
                        syncedNewSlug: false,
                        slugEl: null
                    };
                }
                snapshotItems.push({
                    kind: "input",
                    fieldName: fname,
                    label: spec.label || fname,
                    el: targetEl,
                    before: titleSyncRes.before,
                    applied: titleSyncRes.applied,
                    syncedNewSlug: titleSyncRes.syncedNewSlug,
                    slugEl: titleSyncRes.slugEl
                });
                appliedCount += 1;
            });

            var skipMessages = skippedNonEmptyStreamFields.map(function (item) {
                if (item.fieldName === "intro") {
                    return "文章简介已有内容，为防误覆盖未自动替换，可点击上方「复制」按钮手动粘贴。";
                }
                return (item.label || item.fieldName) + "已有内容，为防误覆盖未自动替换，可点击上方「复制」按钮手动粘贴。";
            });
            if (skippedEmptyTagFields.length > 0) {
                skipMessages.push("未勾选任何可采纳的标签项，已保留原有标签未改动。");
            }

            if (appliedCount > 0) {
                lastSnapshot = snapshotItems;
                undoBtn.disabled = false;
                if (skipMessages.length > 0) {
                    setFeedback(
                        "已回填 " + appliedCount + " 个字段到当前编辑界面（尚未保存，请核对后手动保存草稿或发布）。另外：" + skipMessages.join(" "),
                        "warn"
                    );
                } else {
                    setFeedback("已回填 " + appliedCount + " 个字段到当前编辑界面（尚未保存，请核对后手动保存草稿或发布）。", "ok");
                }
            } else if (skipMessages.length > 0) {
                setFeedback(skipMessages.join(" "), "warn");
            } else {
                setFeedback("未勾选任何可回填的字段。", "warn");
            }
        }

        function handleUndoBackfill() {
            if (!Array.isArray(lastSnapshot) || lastSnapshot.length === 0) return;
            var skippedLabels = [];
            var restoredCount = 0;

            lastSnapshot.forEach(function (item) {
                if (item.kind === "tags" && item.el) {
                    var curTags = readTagsFromInput(item.el);
                    if (!areStringArraysEqual(curTags, item.applied)) {
                        skippedLabels.push(item.label || item.fieldName);
                        return;
                    }
                    if (item.before && item.before.length > 0) {
                        writeTagsToInput(item.el, item.before);
                    } else {
                        writeTagsToInput(item.el, []);
                        item.el.value = item.beforeRawValue || "";
                        item.el.dispatchEvent(new Event("change", { bubbles: true }));
                    }
                    restoredCount += 1;
                } else if (item.kind === "streamfield" && item.rootBlock) {
                    var curStreamState = readStreamFieldComparableState(item.fieldName, item.rootBlock);
                    if (curStreamState !== item.applied) {
                        skippedLabels.push(item.label || item.fieldName);
                        return;
                    }
                    item.rootBlock.setState(cloneJsonValue(item.before) || []);
                    restoredCount += 1;
                } else if (item.kind === "input" && item.el) {
                    var curVal = String(item.el.value !== undefined && item.el.value !== null ? item.el.value : "");
                    if (curVal !== item.applied) {
                        skippedLabels.push(item.label || item.fieldName);
                        return;
                    }
                    if (item.syncedNewSlug && item.slugEl) {
                        item.el.dispatchEvent(new Event("focus", { bubbles: true }));
                    }
                    item.el.value = item.before;
                    item.el.dispatchEvent(new Event("input", { bubbles: true }));
                    if (item.syncedNewSlug && item.slugEl) {
                        item.el.dispatchEvent(new Event("keyup", { bubbles: true }));
                    }
                    item.el.dispatchEvent(new Event("change", { bubbles: true }));
                    if (item.syncedNewSlug && item.slugEl) {
                        item.el.dispatchEvent(new Event("blur", { bubbles: true }));
                    }
                    restoredCount += 1;
                }
            });

            lastSnapshot = null;
            undoBtn.disabled = true;
            if (skippedLabels.length > 0) {
                var prefix = restoredCount > 0 ? "已还原未修改字段；" : "";
                setFeedback(prefix + "已跳过你在采纳后手动编辑过的字段：" + skippedLabels.join("、") + "，保留你的最新修改。", "warn");
            } else if (restoredCount > 0) {
                setFeedback("已撤销本次 AI 回填并还原所有被修改的表单字段。", "ok");
            }
        }

        triggerBtn.addEventListener("click", openDrawer);
        closeBtn.addEventListener("click", function () {
            closeDrawer();
        });
        backdrop.addEventListener("click", function (ev) {
            if (ev.target === backdrop) closeDrawer();
        });
        document.addEventListener("keydown", function (ev) {
            if (ev.key === "Escape" && backdrop.classList.contains("is-open")) {
                closeDrawer();
            }
        });
        generateBtn.addEventListener("click", handleGenerate);
        applyBtn.addEventListener("click", handleApplyBackfill);
        undoBtn.addEventListener("click", handleUndoBackfill);

        // ====================================================================
        // Tab 2 事件与渲染：生成大纲
        // ====================================================================
        fillTitleBtn.addEventListener("click", function () {
            var titleEl = document.querySelector('#id_title, [name="title"]');
            var titleVal = titleEl ? String(titleEl.value || "").trim() : "";
            if (!titleVal) {
                setBoxFeedback(outlineFeedbackBox, "当前页面标题栏为空，请先填写标题或直接在此输入主题。", "warn");
                return;
            }
            outlineTopicInput.value = titleVal.slice(0, 300);
            setBoxFeedback(outlineFeedbackBox, "已从表单标题栏填入文章主题。", "ok");
        });

        function renderOutlineResult(data) {
            clearContainer(outlineResultsBox);
            lastOutlineResponse = data;
            appendRuntimeMeta(outlineResultsBox, data, {
                ai: "外部模型",
                local: "本地结构化大纲骨架"
            });

            var titleCard = document.createElement("div");
            titleCard.className = "cai-field-card";
            var titleHead = document.createElement("div");
            titleHead.className = "cai-field-card-head";
            var titleLabel = document.createElement("strong");
            titleLabel.className = "cai-issue-title";
            titleLabel.textContent = "建议标题";
            var adoptTitleBtn = document.createElement("button");
            adoptTitleBtn.type = "button";
            adoptTitleBtn.className = "button button-small button-secondary";
            adoptTitleBtn.textContent = "一键采纳填标题";
            adoptTitleBtn.addEventListener("click", function () {
                var titleEl = document.querySelector('#id_title, [name="title"]');
                if (!titleEl || !data.title_suggestion) {
                    setBoxFeedback(outlineFeedbackBox, "未找到页面标题输入框。", "warn");
                    return;
                }
                applyTitleWithOptionalSlugSync(titleEl, data.title_suggestion, routeCtx.mode === "create");
                setBoxFeedback(outlineFeedbackBox, "已将建议标题填入当前页面标题栏（尚未保存）。", "ok");
            });
            titleHead.appendChild(titleLabel);
            titleHead.appendChild(adoptTitleBtn);
            titleCard.appendChild(titleHead);

            var titlePreview = document.createElement("pre");
            titlePreview.className = "cai-preview-text";
            titlePreview.textContent = String(data.title_suggestion || "");
            titleCard.appendChild(titlePreview);
            outlineResultsBox.appendChild(titleCard);

            var mdCard = document.createElement("div");
            mdCard.className = "cai-field-card";
            var mdHead = document.createElement("div");
            mdHead.className = "cai-field-card-head";
            var mdTitle = document.createElement("strong");
            mdTitle.className = "cai-issue-title";
            mdTitle.textContent = data.insert_mode === "guide_steps"
                ? "大纲与指南步骤骨架预览"
                : "文章大纲 Markdown 预览";
            var copyOutlineBtn = document.createElement("button");
            copyOutlineBtn.type = "button";
            copyOutlineBtn.className = "button button-small button-secondary";
            copyOutlineBtn.textContent = "一键复制";
            copyOutlineBtn.addEventListener("click", function () {
                copyTextToClipboard(String(data.outline_markdown || ""), copyOutlineBtn);
            });
            mdHead.appendChild(mdTitle);
            mdHead.appendChild(copyOutlineBtn);
            mdCard.appendChild(mdHead);

            if (data.insert_mode === "guide_steps" && Array.isArray(data.blocks_to_insert)) {
                var badgeRow = document.createElement("div");
                badgeRow.className = "cai-note";
                var stepCount = data.blocks_to_insert.filter(function (b) { return b && b.type === "step"; }).length;
                var leadCount = data.blocks_to_insert.filter(function (b) { return b && b.type === "lead"; }).length;
                badgeRow.textContent = "点击「插入到正文末尾」将顺序追加 " + leadCount + " 个导读卡片 + " + stepCount + " 个实操步骤卡片。";
                mdCard.appendChild(badgeRow);
            }

            var mdPre = document.createElement("pre");
            mdPre.className = "cai-preview-text";
            mdPre.textContent = String(data.outline_markdown || "");
            mdCard.appendChild(mdPre);
            outlineResultsBox.appendChild(mdCard);

            outlineInsertBtn.disabled = false;
        }

        outlineGenBtn.addEventListener("click", function () {
            if (!outlineUrl) return;
            var topic = String(outlineTopicInput.value || "").trim();
            if (!topic) {
                setBoxFeedback(outlineFeedbackBox, "请先输入文章主题（或点击「从标题栏填入」）。", "warn");
                return;
            }
            outlineGenBtn.disabled = true;
            outlineInsertBtn.disabled = true;
            setBoxFeedback(outlineFeedbackBox, "正在生成文章大纲骨架…", "ok");

            var payload = Object.assign(buildBasePayload(), {
                style_key: outlineStyleSelect.value || "",
                topic: topic,
                key_points: String(outlinePointsInput.value || ""),
                user_instruction: String(outlineInstrInput.value || "").trim(),
                insert_mode: adapter.supports_guide_steps ? outlineInsertMode : "markdown",
                template_key: tplSelect.value || "",
                allow_external_ai: true
            });

            postJson(outlineUrl, payload).then(function (res) {
                if (!res.httpOk || !res.data || !res.data.ok) {
                    setBoxFeedback(outlineFeedbackBox, (res.data && res.data.error) || "大纲生成失败，请稍后重试。", "danger");
                    return;
                }
                setBoxFeedback(outlineFeedbackBox, "", "");
                renderOutlineResult(res.data);
            }).catch(function () {
                setBoxFeedback(outlineFeedbackBox, "请求大纲生成接口失败，请检查网络连接与登录状态。", "danger");
            }).finally(function () {
                outlineGenBtn.disabled = false;
            });
        });

        outlineInsertBtn.addEventListener("click", function () {
            if (!lastOutlineResponse) return;
            var rootBlock = getStreamFieldRootBlock(bodyFieldName);
            if (!rootBlock || typeof rootBlock.insert !== "function") {
                setBoxFeedback(outlineFeedbackBox, "未找到正文 StreamField 编辑容器，请先点击「一键复制」后手动粘贴。", "warn");
                return;
            }
            var blocksToInsert = Array.isArray(lastOutlineResponse.blocks_to_insert) && lastOutlineResponse.blocks_to_insert.length > 0
                ? lastOutlineResponse.blocks_to_insert
                : [{ type: "markdown", value: String(lastOutlineResponse.outline_markdown || "") }];
            var beforeState = cloneJsonValue(rootBlock.getState() || []);
            var insertedCount = 0;

            blocksToInsert.forEach(function (blk) {
                if (!blk || !blk.type) return;
                var insertIndex = Array.isArray(rootBlock.children) ? rootBlock.children.length : 0;
                var child = rootBlock.insert(prepareBlockForStreamInsert(blk), insertIndex, { animate: true, focus: false });
                if (child && child.element) {
                    child.element.querySelectorAll("textarea").forEach(function (ta) {
                        ta.dispatchEvent(new Event("input", { bubbles: true }));
                        ta.dispatchEvent(new Event("change", { bubbles: true }));
                    });
                }
                insertedCount += 1;
            });

            if (insertedCount > 0) {
                lastOutlineSnapshot = {
                    fieldName: bodyFieldName,
                    rootBlock: rootBlock,
                    beforeState: beforeState,
                    appliedState: readStreamFieldComparableState(bodyFieldName, rootBlock),
                    insertedCount: insertedCount
                };
                outlineUndoBtn.disabled = false;
                setBoxFeedback(
                    outlineFeedbackBox,
                    "已安全追加 " + insertedCount + " 个积木到正文末尾（未覆盖既有内容，请核对后手动保存）。",
                    "ok"
                );
            }
        });

        outlineUndoBtn.addEventListener("click", function () {
            if (!lastOutlineSnapshot || !lastOutlineSnapshot.rootBlock) return;
            var snap = lastOutlineSnapshot;
            var curState = readStreamFieldComparableState(snap.fieldName, snap.rootBlock);
            lastOutlineSnapshot = null;
            outlineUndoBtn.disabled = true;
            if (curState !== snap.appliedState) {
                setBoxFeedback(
                    outlineFeedbackBox,
                    "检测到正文在插入大纲后已被手动修改，已跳过撤销以保留你的最新编辑。",
                    "warn"
                );
                return;
            }
            snap.rootBlock.setState(cloneJsonValue(snap.beforeState) || []);
            setBoxFeedback(outlineFeedbackBox, "已撤销本次大纲插入，正文已恢复到插入前状态。", "ok");
        });

        // ====================================================================
        // Tab 3 事件与渲染：段落改写
        // ====================================================================
        function updateCachedVditorSelection() {
            var captured = captureActiveVditorSelection(bodyFieldName);
            if (captured && captured.selectedText && captured.selectedText.trim()) {
                cachedVditorSelection = captured;
            }
        }
        document.addEventListener("selectionchange", updateCachedVditorSelection);
        document.addEventListener("mouseup", updateCachedVditorSelection);
        document.addEventListener("keyup", updateCachedVditorSelection);
        triggerBtn.addEventListener("mousedown", updateCachedVditorSelection);
        readSelBtn.addEventListener("mousedown", updateCachedVditorSelection);

        function resetRewriteOutputs() {
            lastRewriteResponse = null;
            rewriteApplyBtn.disabled = true;
            clearContainer(rewriteResultsBox);
        }

        function loadSelectionIntoRewrite(selObj) {
            if (!selObj) return false;
            var liveBlk = findLiveMarkdownBlock(bodyFieldName, selObj.blockId, selObj.blockIndex);
            if (!liveBlk) return false;
            var liveText = String(liveBlk.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            var matchStart = selObj.matchStart;
            var matchEnd = selObj.matchEnd;
            if (liveText.slice(matchStart, matchEnd) !== selObj.selectedText) {
                var relocated = locateSelectionInMarkdown(liveText, selObj.selectedText, matchStart);
                if (!relocated) return false;
                matchStart = relocated.start;
                matchEnd = relocated.end;
            }
            rewriteTarget = {
                mode: "selection",
                blockId: liveBlk.id,
                blockIndex: liveBlk.index,
                originalBlockText: liveText,
                matchStart: matchStart,
                matchEnd: matchEnd,
                contextBefore: liveText.slice(Math.max(0, matchStart - 400), matchStart),
                contextAfter: liveText.slice(matchEnd, Math.min(liveText.length, matchEnd + 400))
            };
            rewriteSourceTextarea.value = selObj.selectedText;
            blockSelect.value = liveBlk.id;
            rewriteSourceStatus.textContent = "已锁定：Markdown 块 #" + (liveBlk.index + 1) + " 中的局部选区（已自动抓取前后 400 字上下文）。";
            resetRewriteOutputs();
            return true;
        }

        readSelBtn.addEventListener("click", function () {
            var liveSel = captureActiveVditorSelection(bodyFieldName);
            if (liveSel && loadSelectionIntoRewrite(liveSel)) {
                setBoxFeedback(rewriteFeedbackBox, "已读取当前 Vditor 选区及前后上下文。", "ok");
                return;
            }
            if (cachedVditorSelection && loadSelectionIntoRewrite(cachedVditorSelection)) {
                setBoxFeedback(rewriteFeedbackBox, "已读取最近一次 Vditor 选区及前后上下文。", "ok");
                return;
            }
            setBoxFeedback(
                rewriteFeedbackBox,
                "未检测到 Vditor 编辑区内的选中文本。请先在正文 Markdown 块中拖选一段文字，或从下拉框选择整块载入。",
                "warn"
            );
        });

        function loadBlockIntoRewrite() {
            var selectedId = blockSelect.value;
            if (!selectedId) {
                setBoxFeedback(rewriteFeedbackBox, "请先选择一个 Markdown 块。", "warn");
                return;
            }
            var liveBlk = findLiveMarkdownBlock(bodyFieldName, selectedId, -1);
            if (!liveBlk) {
                setBoxFeedback(rewriteFeedbackBox, "所选 Markdown 块已不存在，已刷新列表。", "warn");
                refreshBlockPickerOptions();
                return;
            }
            var text = String(liveBlk.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            if (!text.trim()) {
                setBoxFeedback(rewriteFeedbackBox, "所选 Markdown 块内容为空，请先输入文字后再改写。", "warn");
                return;
            }
            rewriteTarget = {
                mode: "whole_block",
                blockId: liveBlk.id,
                blockIndex: liveBlk.index,
                originalBlockText: text,
                matchStart: 0,
                matchEnd: text.length,
                contextBefore: "",
                contextAfter: ""
            };
            rewriteSourceTextarea.value = text;
            rewriteSourceStatus.textContent = "已锁定：Markdown 块 #" + (liveBlk.index + 1) + " 整块文本（点击替换将更新该整块）。";
            resetRewriteOutputs();
            setBoxFeedback(rewriteFeedbackBox, "已载入所选 Markdown 块全部文本。", "ok");
        }

        loadBlockBtn.addEventListener("click", loadBlockIntoRewrite);
        blockSelect.addEventListener("change", function () {
            if (blockSelect.value) {
                loadBlockIntoRewrite();
            }
        });

        rewriteSourceTextarea.addEventListener("input", function () {
            if (rewriteTarget.mode !== "manual") {
                var cur = String(rewriteSourceTextarea.value || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
                var expected = rewriteTarget.originalBlockText.slice(rewriteTarget.matchStart, rewriteTarget.matchEnd);
                if (cur !== expected) {
                    rewriteTarget = {
                        mode: "manual",
                        blockId: rewriteTarget.blockId,
                        blockIndex: rewriteTarget.blockIndex,
                        originalBlockText: "",
                        matchStart: 0,
                        matchEnd: 0,
                        contextBefore: "",
                        contextAfter: ""
                    };
                    rewriteSourceStatus.textContent = "当前为手动编辑原文模式（生成后可通过「一键复制建议稿」手动粘贴，或尝试定位块内唯一匹配）。";
                }
            }
        });

        function renderRewriteResult(data) {
            clearContainer(rewriteResultsBox);
            lastRewriteResponse = data;
            appendRuntimeMeta(rewriteResultsBox, data, {
                ai: "外部模型",
                local: "本地确定性规整"
            });

            if (data.preserved_media_refs === false || (data.missing_media_count && data.missing_media_count > 0)) {
                var mediaWarn = document.createElement("div");
                mediaWarn.className = "cai-banner cai-banner--danger";
                mediaWarn.textContent = "警告：AI 改写结果可能遗漏了原文中的 " + (data.missing_media_count || 1) + " 处图片或附件引用！请仔细核对下方差异后再决定是否替换。";
                rewriteResultsBox.appendChild(mediaWarn);
            }

            if (data.change_summary) {
                var summaryCard = document.createElement("div");
                summaryCard.className = "cai-banner cai-banner--ok";
                summaryCard.textContent = "改动说明：" + data.change_summary;
                rewriteResultsBox.appendChild(summaryCard);
            }

            var viewBar = document.createElement("div");
            viewBar.className = "cai-field-label-row";
            var viewSeg = document.createElement("div");
            viewSeg.className = "cai-segmented";
            var diffPane = document.createElement("div");
            var colsPane = document.createElement("div");
            var viewButtons = [];
            var viewModes = [
                { id: "both", label: "同时显示" },
                { id: "diff", label: "行级 Diff" },
                { id: "columns", label: "双栏对比" }
            ];
            function applyDiffViewMode(modeId) {
                activeDiffView = modeId;
                diffPane.hidden = modeId === "columns";
                colsPane.hidden = modeId === "diff";
                viewButtons.forEach(function (item) {
                    item.btn.classList.toggle("is-active", item.id === modeId);
                });
            }
            viewModes.forEach(function (vm) {
                var b = document.createElement("button");
                b.type = "button";
                b.className = "cai-segmented-btn";
                b.textContent = vm.label;
                b.addEventListener("click", function () {
                    applyDiffViewMode(vm.id);
                });
                viewButtons.push({ id: vm.id, btn: b });
                viewSeg.appendChild(b);
            });
            var copyRewriteBtn = document.createElement("button");
            copyRewriteBtn.type = "button";
            copyRewriteBtn.className = "button button-small button-secondary";
            copyRewriteBtn.textContent = "一键复制建议稿";
            copyRewriteBtn.addEventListener("click", function () {
                copyTextToClipboard(String(data.rewritten_text || ""), copyRewriteBtn);
            });
            viewBar.appendChild(viewSeg);
            viewBar.appendChild(copyRewriteBtn);
            rewriteResultsBox.appendChild(viewBar);

            // 行级 Diff 视图（绿增红删）
            var diffCard = document.createElement("div");
            diffCard.className = "cai-field-card";
            var diffHeadTitle = document.createElement("strong");
            diffHeadTitle.className = "cai-issue-title";
            diffHeadTitle.textContent = "行级 Diff（绿色新增 / 红色删除）";
            diffCard.appendChild(diffHeadTitle);
            var diffBox = document.createElement("div");
            diffBox.className = "cai-diff-box";
            var diffLines = Array.isArray(data.diff_lines) ? data.diff_lines : [];
            if (diffLines.length === 0) {
                var noDiff = document.createElement("div");
                noDiff.className = "cai-note";
                noDiff.textContent = "内容无行级变化。";
                diffBox.appendChild(noDiff);
            } else {
                diffLines.forEach(function (dl) {
                    var dtype = dl && dl.type ? dl.type : "equal";
                    var row = document.createElement("div");
                    row.className = "cai-diff-line cai-diff-line--" + dtype;
                    var marker = document.createElement("span");
                    marker.className = "cai-diff-marker";
                    marker.textContent = dtype === "insert" ? "+" : (dtype === "delete" ? "-" : " ");
                    var txt = document.createElement("span");
                    txt.className = "cai-diff-text";
                    txt.textContent = String((dl && dl.text) || "");
                    row.appendChild(marker);
                    row.appendChild(txt);
                    diffBox.appendChild(row);
                });
            }
            diffCard.appendChild(diffBox);
            diffPane.appendChild(diffCard);
            rewriteResultsBox.appendChild(diffPane);

            // 双栏对比视图（390px 窄屏自动上下堆叠）
            var colsWrap = document.createElement("div");
            colsWrap.className = "cai-diff-columns";
            var colOrig = document.createElement("div");
            colOrig.className = "cai-diff-col";
            var colOrigTitle = document.createElement("div");
            colOrigTitle.className = "cai-diff-col-title";
            colOrigTitle.textContent = "原文";
            var colOrigPre = document.createElement("pre");
            colOrigPre.className = "cai-preview-text";
            colOrigPre.textContent = String(data.original_text || "");
            colOrig.appendChild(colOrigTitle);
            colOrig.appendChild(colOrigPre);

            var colNew = document.createElement("div");
            colNew.className = "cai-diff-col";
            var colNewTitle = document.createElement("div");
            colNewTitle.className = "cai-diff-col-title";
            colNewTitle.textContent = "建议稿";
            var colNewPre = document.createElement("pre");
            colNewPre.className = "cai-preview-text";
            colNewPre.textContent = String(data.rewritten_text || "");
            colNew.appendChild(colNewTitle);
            colNew.appendChild(colNewPre);

            colsWrap.appendChild(colOrig);
            colsWrap.appendChild(colNew);
            colsPane.appendChild(colsWrap);
            rewriteResultsBox.appendChild(colsPane);

            applyDiffViewMode(activeDiffView);
            rewriteApplyBtn.disabled = false;
        }

        rewriteGenBtn.addEventListener("click", function () {
            if (!rewriteUrl) return;
            var selectedText = String(rewriteSourceTextarea.value || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            if (!selectedText.trim()) {
                setBoxFeedback(rewriteFeedbackBox, "请先读取 Vditor 选区、载入 Markdown 块或输入待改写文本。", "warn");
                return;
            }
            rewriteGenBtn.disabled = true;
            rewriteApplyBtn.disabled = true;
            setBoxFeedback(rewriteFeedbackBox, "正在生成改写对比…", "ok");

            var payload = Object.assign(buildBasePayload(), {
                selected_text: selectedText,
                action: selectedRewriteAction,
                context_before: rewriteTarget.contextBefore || "",
                context_after: rewriteTarget.contextAfter || "",
                user_instruction: String(rewriteInstrInput.value || "").trim(),
                template_key: tplSelect.value || "",
                allow_external_ai: true
            });

            postJson(rewriteUrl, payload).then(function (res) {
                if (!res.httpOk || !res.data || !res.data.ok) {
                    setBoxFeedback(rewriteFeedbackBox, (res.data && res.data.error) || "段落改写失败，请稍后重试。", "danger");
                    return;
                }
                setBoxFeedback(rewriteFeedbackBox, "", "");
                renderRewriteResult(res.data);
            }).catch(function () {
                setBoxFeedback(rewriteFeedbackBox, "请求段落改写接口失败，请检查网络连接与登录状态。", "danger");
            }).finally(function () {
                rewriteGenBtn.disabled = false;
            });
        });

        rewriteApplyBtn.addEventListener("click", function () {
            if (!lastRewriteResponse || typeof lastRewriteResponse.rewritten_text !== "string") return;
            var origText = String(lastRewriteResponse.original_text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            var newText = String(lastRewriteResponse.rewritten_text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            var liveBlk = findLiveMarkdownBlock(bodyFieldName, rewriteTarget.blockId, rewriteTarget.blockIndex);
            if (!liveBlk) {
                setBoxFeedback(rewriteFeedbackBox, "未锁定目标正文 Markdown 块，请点击「一键复制建议稿」手动粘贴。", "warn");
                return;
            }
            var curBlockText = String(liveBlk.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            var nextBlockText = "";

            if (rewriteTarget.mode === "whole_block") {
                if (curBlockText !== origText) {
                    setBoxFeedback(rewriteFeedbackBox, "检测到目标 Markdown 块内容已变化，为防误覆盖已中止替换，请重新载入或一键复制。", "warn");
                    return;
                }
                nextBlockText = newText;
            } else if (rewriteTarget.mode === "selection") {
                if (curBlockText.slice(rewriteTarget.matchStart, rewriteTarget.matchEnd) === origText) {
                    nextBlockText =
                        curBlockText.slice(0, rewriteTarget.matchStart) +
                        newText +
                        curBlockText.slice(rewriteTarget.matchEnd);
                } else {
                    var relocated = locateSelectionInMarkdown(curBlockText, origText, rewriteTarget.matchStart);
                    if (!relocated) {
                        setBoxFeedback(rewriteFeedbackBox, "正文选区原文已发生变化，无法精确定位替换位置，请重新读取选区或一键复制。", "warn");
                        return;
                    }
                    nextBlockText =
                        curBlockText.slice(0, relocated.start) +
                        newText +
                        curBlockText.slice(relocated.end);
                }
            } else {
                // 手动编辑模式：仅当目标块内存在唯一精确匹配时安全替换，否则引导手动复制
                var firstIdx = curBlockText.indexOf(origText);
                var secondIdx = firstIdx !== -1 ? curBlockText.indexOf(origText, firstIdx + Math.max(1, origText.length)) : -1;
                if (firstIdx === -1 || secondIdx !== -1) {
                    setBoxFeedback(rewriteFeedbackBox, "当前文本为手动输入或存在多处重复，请点击「一键复制建议稿」手动替换。", "warn");
                    return;
                }
                nextBlockText =
                    curBlockText.slice(0, firstIdx) +
                    newText +
                    curBlockText.slice(firstIdx + origText.length);
            }

            if (!setMarkdownBlockText(bodyFieldName, liveBlk, nextBlockText)) {
                setBoxFeedback(rewriteFeedbackBox, "写入目标 Markdown 块失败，请点击「一键复制建议稿」手动粘贴。", "danger");
                return;
            }

            lastRewriteSnapshot = {
                fieldName: bodyFieldName,
                blockId: liveBlk.id,
                blockIndex: liveBlk.index,
                beforeBlockText: curBlockText,
                appliedBlockText: nextBlockText
            };
            rewriteUndoBtn.disabled = false;
            refreshBlockPickerOptions();
            setBoxFeedback(rewriteFeedbackBox, "已替换 Markdown 块 #" + (liveBlk.index + 1) + " 中的对应文本（未破坏相邻积木，请核对后手动保存）。", "ok");
        });

        rewriteUndoBtn.addEventListener("click", function () {
            if (!lastRewriteSnapshot) return;
            var snap = lastRewriteSnapshot;
            lastRewriteSnapshot = null;
            rewriteUndoBtn.disabled = true;
            var liveBlk = findLiveMarkdownBlock(snap.fieldName, snap.blockId, snap.blockIndex);
            if (!liveBlk) {
                setBoxFeedback(rewriteFeedbackBox, "目标 Markdown 块已不存在，无法撤销。", "warn");
                return;
            }
            var curText = String(liveBlk.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
            if (curText !== snap.appliedBlockText) {
                setBoxFeedback(rewriteFeedbackBox, "检测到该 Markdown 块在替换后已被手动编辑，已跳过撤销以保留你的最新内容。", "warn");
                return;
            }
            setMarkdownBlockText(snap.fieldName, liveBlk, snap.beforeBlockText);
            refreshBlockPickerOptions();
            setBoxFeedback(rewriteFeedbackBox, "已撤销本次段落替换，恢复替换前原文。", "ok");
        });

        // ====================================================================
        // Tab 4 事件与渲染：发布体检
        // ====================================================================
        var STALE_NOTICE_TEXT = "正文或相关字段已修改，当前体检结果可能已失效。请重新体检后定位。";
        var FALLBACK_BLOCK_LOCATE_MSG = "已定位到对应积木，未能准确匹配原文段落，请在高亮区域内检查。";

        function getPageEditForm() {
            return document.getElementById("page-edit-form") || document.querySelector("form[data-edit-form]");
        }

        function buildAdapterFieldSpecMap() {
            var map = {};
            var targetFields = Array.isArray(adapter.target_fields) ? adapter.target_fields : [];
            targetFields.forEach(function (spec) {
                if (spec && spec.field_name) map[spec.field_name] = spec;
            });
            return map;
        }

        function buildRelevantStructureFieldNames() {
            var names = {
                title: true,
                summary: true,
                intro: true,
                tags: true,
                featured_image: true,
                topic: true,
                repo_url: true
            };
            (Array.isArray(adapter.source_fields) ? adapter.source_fields : ["body"]).forEach(function (f) {
                if (f) names[String(f)] = true;
            });
            (Array.isArray(adapter.structure_target_fields) ? adapter.structure_target_fields : []).forEach(function (f) {
                if (f) names[String(f)] = true;
            });
            (Array.isArray(adapter.target_fields) ? adapter.target_fields : []).forEach(function (spec) {
                if (spec && spec.field_name) names[String(spec.field_name)] = true;
            });
            return names;
        }

        var relevantStructureFields = buildRelevantStructureFieldNames();

        function isRelevantStructureEventTarget(targetNode) {
            if (!targetNode || targetNode.nodeType !== 1) return false;
            if (backdrop.contains(targetNode)) return false;
            var nameAttr = String(targetNode.getAttribute("name") || "");
            if (nameAttr === "csrfmiddlewaretoken") return false;
            if (nameAttr) {
                if (relevantStructureFields[nameAttr]) return true;
                var keys = Object.keys(relevantStructureFields);
                for (var i = 0; i < keys.length; i += 1) {
                    if (nameAttr.indexOf(keys[i] + "-") === 0) return true;
                }
            }
            if (
                targetNode.closest &&
                (
                    targetNode.closest(".Draftail-Editor") ||
                    targetNode.closest("[data-cb-vditor-field]") ||
                    targetNode.closest("[data-streamfield-child]") ||
                    targetNode.closest(".tagit")
                )
            ) {
                return true;
            }
            var cp = targetNode.closest ? targetNode.closest("[data-contentpath]") : null;
            if (cp) {
                var cpName = String(cp.getAttribute("data-contentpath") || "").trim();
                if (cpName && relevantStructureFields[cpName]) return true;
            }
            return false;
        }

        function captureStructureCheckInput() {
            var blocks = collectStructureCheckBlocks(adapter.source_fields);
            var meta = collectLivePageMeta(adapter);
            return {
                blocks: blocks,
                meta: meta,
                snapshot: JSON.stringify({ blocks: blocks, meta: meta })
            };
        }

        function ensureStructureStaleBanner() {
            if (structureStaleBanner && structureStaleBanner.parentNode === checkResultsBox) {
                return structureStaleBanner;
            }
            var banner = document.createElement("div");
            banner.className = "cai-banner cai-banner--warn cai-stale-banner";
            banner.setAttribute("role", "status");
            banner.setAttribute("aria-live", "polite");
            banner.hidden = true;

            var textEl = document.createElement("p");
            textEl.className = "cai-stale-banner-text";
            textEl.textContent = STALE_NOTICE_TEXT;
            banner.appendChild(textEl);

            var recheckBtn = document.createElement("button");
            recheckBtn.type = "button";
            recheckBtn.className = "button button-small button-secondary";
            recheckBtn.textContent = "重新体检";
            recheckBtn.addEventListener("click", function () {
                runStructureCheck();
            });
            banner.appendChild(recheckBtn);

            structureStaleBanner = banner;
            if (checkResultsBox.firstChild) {
                checkResultsBox.insertBefore(banner, checkResultsBox.firstChild);
            } else {
                checkResultsBox.appendChild(banner);
            }
            return banner;
        }

        function syncStructureLocateButtonsDisabled(disabled) {
            if (structureCheckRenderer) {
                structureCheckRenderer.syncLocateButtonsDisabled(disabled);
            }
        }

        function setStructureCheckStale(isStale) {
            structureCheckState.stale = Boolean(isStale);
            if (!isStale) {
                structureCheckState.maybeDirty = false;
            }
            if (structureCheckState.hasResult) {
                var banner = ensureStructureStaleBanner();
                banner.hidden = !structureCheckState.stale;
                syncStructureLocateButtonsDisabled(structureCheckState.stale);
            } else if (structureStaleBanner) {
                structureStaleBanner.hidden = true;
            }
        }

        function verifyStructureCheckFreshness() {
            if (!structureCheckState.hasResult || structureCheckState.snapshot === null) {
                return false;
            }
            var latest = captureStructureCheckInput();
            var unchanged = latest.snapshot === structureCheckState.snapshot;
            setStructureCheckStale(!unchanged);
            return unchanged;
        }

        (function bindStructureDirtyListeners() {
            var form = getPageEditForm();
            if (!form) return;
            function onFormEditEvent(ev) {
                if (!structureCheckState.hasResult || structureCheckState.stale) return;
                if (!isRelevantStructureEventTarget(ev.target)) return;
                structureCheckState.maybeDirty = true;
                setStructureCheckStale(true);
            }
            form.addEventListener("input", onFormEditEvent, true);
            form.addEventListener("change", onFormEditEvent, true);
        })();

        function isElementVisible(el) {
            if (!el || !el.isConnected) return false;
            var st = window.getComputedStyle ? window.getComputedStyle(el) : null;
            if (st && (st.display === "none" || st.visibility === "hidden")) return false;
            if (el.getClientRects && el.getClientRects().length === 0) return false;
            return true;
        }

        function applyLocateHighlight(el) {
            if (activeLocateHighlight.timer) {
                clearTimeout(activeLocateHighlight.timer);
                activeLocateHighlight.timer = null;
            }
            if (activeLocateHighlight.el && activeLocateHighlight.el.classList) {
                activeLocateHighlight.el.classList.remove("cai-locate-target");
            }
            activeLocateHighlight.el = null;
            if (!el || !el.classList) return;
            el.classList.remove("cai-locate-target");
            void el.offsetWidth;
            el.classList.add("cai-locate-target");
            activeLocateHighlight.el = el;
            activeLocateHighlight.timer = setTimeout(function () {
                if (activeLocateHighlight.el && activeLocateHighlight.el.classList) {
                    activeLocateHighlight.el.classList.remove("cai-locate-target");
                }
                activeLocateHighlight.el = null;
                activeLocateHighlight.timer = null;
            }, 2000);
        }

        function getScrollBehavior() {
            var reduced = Boolean(
                window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches
            );
            return reduced ? "auto" : "smooth";
        }

        function safeFocusElement(el) {
            if (!el || typeof el.focus !== "function") return false;
            try {
                el.focus({ preventScroll: true });
                return true;
            } catch (_e) {
                try {
                    el.focus();
                    return true;
                } catch (_e2) {
                    return false;
                }
            }
        }

        function findFirstVisibleElement(root, selectors) {
            if (!root || typeof root.querySelectorAll !== "function") return null;
            for (var i = 0; i < selectors.length; i += 1) {
                var list = root.querySelectorAll(selectors[i]);
                for (var j = 0; j < list.length; j += 1) {
                    var node = list[j];
                    if (node.disabled) continue;
                    if (node.type === "hidden") continue;
                    if (isElementVisible(node)) return node;
                }
            }
            return null;
        }

        function resolveFieldLocateTarget(fieldName) {
            var specMap = buildAdapterFieldSpecMap();
            var spec = specMap[fieldName] || null;
            var form = getPageEditForm() || document;
            var streamRoot = document.getElementById(fieldName + "-root");
            if (streamRoot) {
                var sfContainer = streamRoot.closest("[data-contentpath]") || streamRoot.closest(".w-field") || streamRoot;
                return {
                    widgetKind: "streamfield",
                    fieldName: fieldName,
                    containerEl: sfContainer,
                    streamRootEl: streamRoot,
                    inputEl: null
                };
            }

            var inputEl = spec ? findFieldElement(spec) : null;
            if (!inputEl) {
                inputEl = form.querySelector('#id_' + cssAttrEscape(fieldName) + ', [name="' + cssAttrEscape(fieldName) + '"]');
            }
            var cpEl = form.querySelector('[data-contentpath="' + cssAttrEscape(fieldName) + '"]');

            if (!inputEl && !cpEl) {
                return null;
            }

            var containerEl = cpEl ||
                (inputEl && (inputEl.closest("[data-chooser-widget], .chooser, .w-field, [data-panel]") || inputEl.parentElement)) ||
                inputEl;

            var widgetKind = "input";
            if (
                (spec && spec.kind === "tags") ||
                fieldName === "tags" ||
                (containerEl && containerEl.querySelector(".tagit"))
            ) {
                widgetKind = "tags";
            } else if (
                (inputEl && inputEl.type === "hidden" && containerEl && containerEl.querySelector("[data-chooser-action-choose], .action-choose, [data-chooser-widget]")) ||
                (containerEl && containerEl.matches && containerEl.matches("[data-chooser-widget], .chooser")) ||
                (inputEl && inputEl.type === "hidden" && fieldName.indexOf("image") !== -1)
            ) {
                widgetKind = "chooser";
            } else if (inputEl && inputEl.draftailEditor) {
                widgetKind = "draftail";
            }

            return {
                widgetKind: widgetKind,
                fieldName: fieldName,
                containerEl: containerEl,
                inputEl: inputEl
            };
        }

        function resolveStructureBlockTarget(fieldName, target) {
            var items = listLiveStructureBlocks(fieldName);
            var expectedId = normalizeRealBlockId(target.block_id);
            var expectedType = String(target.block_type || "").trim().toLowerCase();
            var expectedIdx = (typeof target.block_index === "number" && isFinite(target.block_index) && target.block_index >= 0)
                ? target.block_index
                : -1;

            var matched = null;
            var i;
            if (expectedId) {
                // 有真实 block_id 时必须按 ID 命中；找不到时严禁回退到旧索引
                for (i = 0; i < items.length; i += 1) {
                    if (items[i].id === expectedId) {
                        matched = items[i];
                        break;
                    }
                }
                if (!matched) return null;
            } else if (expectedIdx >= 0) {
                for (i = 0; i < items.length; i += 1) {
                    if (items[i].index === expectedIdx) {
                        matched = items[i];
                        break;
                    }
                }
                if (!matched) return null;
            } else {
                return null;
            }

            if (expectedType && matched.lowerType !== expectedType) {
                return null;
            }
            if (!matched.element || !matched.element.isConnected) {
                return null;
            }
            return matched;
        }

        function activateAncestorWagtailTabs(anchorEl) {
            if (!anchorEl) return false;
            var tabPanels = [];
            var cur = anchorEl;
            while (cur && cur !== document.body) {
                if (cur.getAttribute && cur.getAttribute("role") === "tabpanel") {
                    tabPanels.push(cur);
                }
                cur = cur.parentElement;
            }
            tabPanels.reverse();
            var clicked = false;
            tabPanels.forEach(function (panelEl) {
                var tabBtn = null;
                var labelledBy = String(panelEl.getAttribute("aria-labelledby") || "").trim();
                if (labelledBy) {
                    var ids = labelledBy.split(/\s+/);
                    for (var i = 0; i < ids.length; i += 1) {
                        var candidate = document.getElementById(ids[i]);
                        if (candidate && candidate.getAttribute("role") === "tab") {
                            tabBtn = candidate;
                            break;
                        }
                    }
                }
                if (!tabBtn && panelEl.id) {
                    tabBtn = document.querySelector('[role="tab"][aria-controls="' + cssAttrEscape(panelEl.id) + '"]');
                }
                if (tabBtn && tabBtn.getAttribute("aria-selected") !== "true") {
                    tabBtn.click();
                    clicked = true;
                }
            });
            return clicked;
        }

        function expandAncestorPanels(anchorEl) {
            if (!anchorEl) return false;
            var clicked = false;
            var panels = [];
            var detailsList = [];
            var cur = anchorEl;
            while (cur && cur !== document.body) {
                if (cur.hasAttribute && cur.hasAttribute("data-panel")) {
                    panels.push(cur);
                }
                if (cur.tagName === "DETAILS" && !cur.open) {
                    detailsList.push(cur);
                }
                cur = cur.parentElement;
            }
            panels.reverse();
            detailsList.reverse();

            detailsList.forEach(function (det) {
                det.open = true;
                clicked = true;
            });

            panels.forEach(function (panelEl) {
                var toggles = panelEl.querySelectorAll('[data-panel-toggle][aria-expanded="false"]');
                toggles.forEach(function (toggleBtn) {
                    if (toggleBtn.getAttribute("aria-expanded") !== "false") return;
                    if (toggleBtn.closest("[data-panel]") !== panelEl) return;
                    var ctrlIds = String(toggleBtn.getAttribute("aria-controls") || "").trim();
                    if (!ctrlIds) return;
                    var ids = ctrlIds.split(/\s+/);
                    var controlsAnchor = false;
                    for (var i = 0; i < ids.length; i += 1) {
                        var controlled = document.getElementById(ids[i]);
                        if (!controlled) continue;
                        if (
                            controlled === anchorEl ||
                            controlled.contains(anchorEl) ||
                            (panelEl === anchorEl && anchorEl.contains(controlled))
                        ) {
                            controlsAnchor = true;
                            break;
                        }
                    }
                    if (controlsAnchor) {
                        toggleBtn.click();
                        clicked = true;
                    }
                });
            });

            // 同时检查目标积木自身是否处于 Wagtail 折叠态（带 aria-controls 指向积木内容）
            var sfChild = anchorEl.matches && anchorEl.matches("[data-streamfield-child]")
                ? anchorEl
                : (anchorEl.closest ? anchorEl.closest("[data-streamfield-child]") : null);
            if (sfChild) {
                var sfToggles = sfChild.querySelectorAll('[data-panel-toggle][aria-expanded="false"], button[aria-expanded="false"][aria-controls]');
                sfToggles.forEach(function (btn) {
                    if (btn.getAttribute("aria-expanded") !== "false") return;
                    if (btn.closest("[data-streamfield-child]") !== sfChild) return;
                    var ctrlId = String(btn.getAttribute("aria-controls") || "").trim();
                    if (!ctrlId) return;
                    var controlled = document.getElementById(ctrlId);
                    if (controlled && sfChild.contains(controlled) && (controlled === anchorEl || controlled.contains(anchorEl) || sfChild === anchorEl)) {
                        btn.click();
                        clicked = true;
                    }
                });
            }

            return clicked;
        }

        function waitForTargetLayout(anchorEl, timeoutMs, callback) {
            var deadline = Date.now() + (timeoutMs || 450);
            var frames = 0;
            function tick() {
                frames += 1;
                // 首帧后再补充检查一次内部新显露的折叠面板
                if (frames === 1) {
                    expandAncestorPanels(anchorEl);
                }
                if ((frames >= 2 && isElementVisible(anchorEl)) || Date.now() >= deadline) {
                    callback();
                    return;
                }
                if (typeof window.requestAnimationFrame === "function") {
                    window.requestAnimationFrame(tick);
                } else {
                    setTimeout(tick, 32);
                }
            }
            if (typeof window.requestAnimationFrame === "function") {
                window.requestAnimationFrame(tick);
            } else {
                setTimeout(tick, 32);
            }
        }

        function locateInDraftailReadOnly(draftailInput, scopeEl, target, isSnippetTarget) {
            var editorRoot = (draftailInput && draftailInput.closest && draftailInput.closest(".Draftail-Editor")) ||
                (scopeEl && scopeEl.querySelector(".Draftail-Editor"));
            var matchedNode = null;
            var needle = String((target && (target.snippet || target.heading)) || "").replace(/\s+/g, " ").trim();

            if (editorRoot && needle) {
                var blockNodes = editorRoot.querySelectorAll('[data-block="true"]');
                if (!blockNodes || blockNodes.length === 0) {
                    blockNodes = editorRoot.querySelectorAll(".public-DraftStyleDefault-block");
                }
                var prefix = needle.length > 24 ? needle.slice(0, 24) : "";
                for (var i = 0; i < blockNodes.length; i += 1) {
                    if (!isElementVisible(blockNodes[i])) continue;
                    var txt = String(blockNodes[i].textContent || "").replace(/\s+/g, " ").trim();
                    if (txt && (txt.indexOf(needle) !== -1 || (prefix && txt.indexOf(prefix) !== -1))) {
                        matchedNode = blockNodes[i];
                        break;
                    }
                }
            }

            var highlightEl = matchedNode || editorRoot || scopeEl;
            if (draftailInput && draftailInput.draftailEditor && typeof draftailInput.draftailEditor.focus === "function") {
                try {
                    draftailInput.draftailEditor.focus();
                } catch (_e) {
                    // ignore focus error
                }
            }
            if (highlightEl && typeof highlightEl.scrollIntoView === "function") {
                highlightEl.scrollIntoView({ behavior: getScrollBehavior(), block: "center" });
            }
            applyLocateHighlight(highlightEl);
            if (isSnippetTarget && !matchedNode) {
                setBoxFeedback(checkFeedbackBox, FALLBACK_BLOCK_LOCATE_MSG, "warn");
                showLocateToast(FALLBACK_BLOCK_LOCATE_MSG);
                return false;
            }
            return true;
        }

        function focusAndSelectPlainInput(inputEl, snippet) {
            if (!inputEl) return false;
            safeFocusElement(inputEl);
            var needle = String(snippet || "").trim();
            if (needle && typeof inputEl.setSelectionRange === "function" && typeof inputEl.value === "string") {
                var idx = inputEl.value.indexOf(needle);
                if (idx !== -1) {
                    try {
                        inputEl.setSelectionRange(idx, idx + needle.length);
                    } catch (_e) {
                        // 非可选文本输入类型（如 number/select）忽略
                    }
                }
            }
            return true;
        }

        function findVditorWidgetForBlock(blockItem, scopeEl) {
            if (blockItem && blockItem.child && blockItem.child.block && typeof blockItem.child.block.locateText === "function") {
                return blockItem.child.block;
            }
            var host = scopeEl || (blockItem && blockItem.element);
            if (!host) return null;
            var fieldEl = host.matches && host.matches("[data-cb-vditor-field]")
                ? host
                : host.querySelector("[data-cb-vditor-field]");
            if (fieldEl && fieldEl._cbVditorWidget && typeof fieldEl._cbVditorWidget.locateText === "function") {
                return fieldEl._cbVditorWidget;
            }
            return null;
        }

        function findSubfieldTargetInBlock(blockItem, subfieldName) {
            if (!blockItem || !blockItem.element || !subfieldName) return null;
            var scope = blockItem.element;
            var escapedSub = cssAttrEscape(subfieldName);
            var exactPrefix = blockItem.domPrefix ? (blockItem.domPrefix + "-" + subfieldName) : "";
            var el = null;
            if (exactPrefix) {
                el = scope.querySelector('[name="' + cssAttrEscape(exactPrefix) + '"]');
            }
            if (!el) {
                el = scope.querySelector('[name$="-' + escapedSub + '"]');
            }
            var cp = scope.querySelector('[data-contentpath="' + escapedSub + '"]');
            if (!el && !cp) return null;
            return {
                inputEl: el,
                containerEl: cp || (el && (el.closest(".w-field, [data-cb-vditor-field], [data-chooser-widget]") || el.parentElement)) || scope
            };
        }

        function performFieldFocusAndHighlight(resolvedField, target) {
            var containerEl = resolvedField.containerEl;
            var inputEl = resolvedField.inputEl;
            var behavior = getScrollBehavior();

            if (resolvedField.widgetKind === "streamfield") {
                var sfRoot = resolvedField.streamRootEl || containerEl;
                var sfBlocks = listLiveStructureBlocks(resolvedField.fieldName);
                var focusTarget = null;
                if (sfBlocks.length > 0 && sfBlocks[0].element) {
                    var firstVditor = findVditorWidgetForBlock(sfBlocks[0], sfBlocks[0].element);
                    if (firstVditor) {
                        if (typeof containerEl.scrollIntoView === "function") {
                            containerEl.scrollIntoView({ behavior: behavior, block: "center" });
                        }
                        firstVditor.focus();
                        applyLocateHighlight(sfBlocks[0].element);
                        return;
                    }
                    focusTarget = findFirstVisibleElement(sfBlocks[0].element, [
                        'input:not([type="hidden"])',
                        "textarea",
                        "select",
                        '[contenteditable="true"]',
                        "button"
                    ]);
                }
                if (!focusTarget) {
                    focusTarget = findFirstVisibleElement(sfRoot, [
                        "button.c-sf-add-button",
                        'button[data-streamfield-action="ADD"]',
                        "button"
                    ]);
                }
                if (typeof containerEl.scrollIntoView === "function") {
                    containerEl.scrollIntoView({ behavior: behavior, block: "center" });
                }
                if (focusTarget) safeFocusElement(focusTarget);
                applyLocateHighlight(containerEl);
                return;
            }

            if (resolvedField.widgetKind === "tags") {
                var tagInput = findFirstVisibleElement(containerEl, [
                    ".tagit-new input",
                    'input.ui-widget-content:not([type="hidden"])',
                    'input:not([type="hidden"])'
                ]) || (isElementVisible(inputEl) ? inputEl : null);
                var tagScrollEl = tagInput || containerEl;
                if (tagScrollEl && typeof tagScrollEl.scrollIntoView === "function") {
                    tagScrollEl.scrollIntoView({ behavior: behavior, block: "center" });
                }
                if (tagInput) safeFocusElement(tagInput);
                applyLocateHighlight(containerEl || tagInput);
                return;
            }

            if (resolvedField.widgetKind === "chooser") {
                var chooserBtn = findFirstVisibleElement(containerEl, [
                    "button[data-chooser-action-choose]",
                    ".action-choose",
                    "button"
                ]);
                if (containerEl && typeof containerEl.scrollIntoView === "function") {
                    containerEl.scrollIntoView({ behavior: behavior, block: "center" });
                }
                if (chooserBtn) safeFocusElement(chooserBtn);
                applyLocateHighlight(containerEl || chooserBtn);
                return;
            }

            if (resolvedField.widgetKind === "draftail" && inputEl) {
                locateInDraftailReadOnly(inputEl, containerEl, target, false);
                return;
            }

            var visibleInput = (inputEl && isElementVisible(inputEl))
                ? inputEl
                : findFirstVisibleElement(containerEl, [
                    'input:not([type="hidden"])',
                    "textarea",
                    "select",
                    "button"
                ]);
            var scrollNode = visibleInput || containerEl;
            if (scrollNode && typeof scrollNode.scrollIntoView === "function") {
                scrollNode.scrollIntoView({ behavior: behavior, block: "center" });
            }
            if (visibleInput) {
                focusAndSelectPlainInput(visibleInput, target && target.snippet);
            }
            applyLocateHighlight(visibleInput || containerEl);
        }

        function performBlockFocusAndHighlight(blockItem, target) {
            var blockEl = blockItem.element;
            var behavior = getScrollBehavior();
            var isSnippet = String(target.kind || "") === "snippet";
            var subfieldName = String(target.subfield || target.sub_field || "").trim();

            if (subfieldName) {
                var subTarget = findSubfieldTargetInBlock(blockItem, subfieldName);
                if (subTarget) {
                    var subVditor = findVditorWidgetForBlock(null, subTarget.containerEl);
                    if (subVditor) {
                        if (typeof subTarget.containerEl.scrollIntoView === "function") {
                            subTarget.containerEl.scrollIntoView({ behavior: behavior, block: "center" });
                        }
                        if (isSnippet) {
                            var subLoc = subVditor.locateText({
                                line: target.line,
                                snippet: target.snippet,
                                heading: target.heading
                            });
                            applyLocateHighlight(subTarget.containerEl);
                            if (!subLoc || !subLoc.matched) {
                                setBoxFeedback(checkFeedbackBox, FALLBACK_BLOCK_LOCATE_MSG, "warn");
                                showLocateToast(FALLBACK_BLOCK_LOCATE_MSG);
                            }
                        } else {
                            subVditor.focus();
                            applyLocateHighlight(subTarget.containerEl);
                        }
                        return;
                    }
                    if (subTarget.inputEl && subTarget.inputEl.draftailEditor) {
                        locateInDraftailReadOnly(subTarget.inputEl, subTarget.containerEl, target, isSnippet);
                        return;
                    }
                    var visibleSub = (subTarget.inputEl && isElementVisible(subTarget.inputEl))
                        ? subTarget.inputEl
                        : findFirstVisibleElement(subTarget.containerEl, [
                            'input:not([type="hidden"])',
                            "textarea",
                            "select",
                            "button"
                        ]);
                    var subScrollNode = visibleSub || subTarget.containerEl || blockEl;
                    if (subScrollNode && typeof subScrollNode.scrollIntoView === "function") {
                        subScrollNode.scrollIntoView({ behavior: behavior, block: "center" });
                    }
                    if (visibleSub) {
                        focusAndSelectPlainInput(visibleSub, target.snippet);
                    }
                    applyLocateHighlight(visibleSub || subTarget.containerEl || blockEl);
                    return;
                }
            }

            var vditorWidget = findVditorWidgetForBlock(blockItem, blockEl);
            if (vditorWidget) {
                if (typeof blockEl.scrollIntoView === "function") {
                    blockEl.scrollIntoView({ behavior: behavior, block: "center" });
                }
                if (isSnippet) {
                    var locRes = vditorWidget.locateText({
                        line: target.line,
                        snippet: target.snippet,
                        heading: target.heading
                    });
                    applyLocateHighlight(blockEl);
                    if (!locRes || !locRes.matched) {
                        setBoxFeedback(checkFeedbackBox, FALLBACK_BLOCK_LOCATE_MSG, "warn");
                        showLocateToast(FALLBACK_BLOCK_LOCATE_MSG);
                    }
                } else {
                    vditorWidget.focus();
                    applyLocateHighlight(blockEl);
                }
                return;
            }

            var draftailInput = findDraftailInputInScope(blockEl, "");
            if (draftailInput) {
                locateInDraftailReadOnly(draftailInput, blockEl, target, isSnippet);
                return;
            }

            if (typeof blockEl.scrollIntoView === "function") {
                blockEl.scrollIntoView({ behavior: behavior, block: "center" });
            }
            var fallbackCtrl = findFirstVisibleElement(blockEl, [
                'input:not([type="hidden"])',
                "textarea",
                "select",
                '[contenteditable="true"]',
                "button"
            ]);
            if (fallbackCtrl) {
                focusAndSelectPlainInput(fallbackCtrl, target.snippet);
            }
            applyLocateHighlight(blockEl);
            if (isSnippet) {
                setBoxFeedback(checkFeedbackBox, FALLBACK_BLOCK_LOCATE_MSG, "warn");
                showLocateToast(FALLBACK_BLOCK_LOCATE_MSG);
            }
        }

        function locateStructureIssueTarget(issue) {
            var target = issue && issue.target;
            if (!isValidStructureTarget(target)) return;

            // 第 1 步：点击定位前强复核完整快照；已变更则保留抽屉并提示重检
            if (!verifyStructureCheckFreshness()) {
                if (structureStaleBanner && typeof structureStaleBanner.scrollIntoView === "function") {
                    structureStaleBanner.scrollIntoView({ block: "nearest" });
                }
                return;
            }

            // 第 2 步：在关闭抽屉前校验目标节点是否存在（含 block_id 与 block_type 核验）
            var kind = String(target.kind || "").trim();
            var fieldName = String(target.field || bodyFieldName).trim();
            var resolvedField = null;
            var resolvedBlock = null;
            var anchorEl = null;

            if (kind === "field") {
                resolvedField = resolveFieldLocateTarget(fieldName);
                if (!resolvedField || !resolvedField.containerEl) {
                    setBoxFeedback(checkFeedbackBox, "未在当前编辑界面找到目标字段，请重新体检后再试。", "warn");
                    return;
                }
                anchorEl = resolvedField.streamRootEl || resolvedField.containerEl;
            } else {
                resolvedBlock = resolveStructureBlockTarget(fieldName, target);
                if (!resolvedBlock || !resolvedBlock.element) {
                    setStructureCheckStale(true);
                    setBoxFeedback(checkFeedbackBox, "目标积木位置或类型已变更，请重新体检后再定位。", "warn");
                    return;
                }
                anchorEl = resolvedBlock.element;
            }

            // 第 3 步：关闭抽屉且不把焦点抢回触发按钮
            clearLocateToast();
            setBoxFeedback(checkFeedbackBox, "", "");
            closeDrawer({ restoreFocus: false });

            // 第 4 步：切换 Wagtail 原生 Tab（按 aria-labelledby 匹配 [role="tab"]）
            activateAncestorWagtailTabs(anchorEl);

            // 第 5 步：由外向内展开折叠面板与积木，并等待布局就绪（有界超时）
            expandAncestorPanels(anchorEl);
            waitForTargetLayout(anchorEl, 450, function () {
                // 第 6 步：滚动、只读聚焦与高亮目标
                if (kind === "field") {
                    performFieldFocusAndHighlight(resolvedField, target);
                } else {
                    performBlockFocusAndHighlight(resolvedBlock, target);
                }
            });
        }

        var structureFieldLabels = (function buildStructureFieldLabelMap() {
            var map = Object.assign({}, STRUCTURE_FIELD_LABELS);
            var targetFields = Array.isArray(adapter.target_fields) ? adapter.target_fields : [];
            targetFields.forEach(function (spec) {
                if (spec && spec.field_name && spec.label && !map[spec.field_name]) {
                    map[spec.field_name] = String(spec.label);
                }
            });
            return map;
        })();

        var structureCheckRenderer = createStructureCheckRenderer({
            doc: document,
            resultsBox: checkResultsBox,
            isStale: function () { return Boolean(structureCheckState.stale); },
            onLocate: locateStructureIssueTarget,
            fieldLabels: structureFieldLabels,
            onBeforeRender: function (container, data) {
                structureStaleBanner = null;
                ensureStructureStaleBanner();
                appendRuntimeMeta(container, data, {
                    "local+ai": "本地确定性规则 + AI 深度审读",
                    "local": "本地确定性规则（零外发）"
                });
            }
        });

        function renderStructureCheckResult(data) {
            structureCheckRenderer.render(data);
        }

        function runStructureCheck() {
            if (!structureCheckUrl) return;
            var reqId = structureCheckState.requestId + 1;
            structureCheckState.requestId = reqId;
            runCheckBtn.disabled = true;
            clearLocateToast();
            setBoxFeedback(checkFeedbackBox, "正在采集当前页面正文与元数据执行发布前体检…", "ok");

            var captured = captureStructureCheckInput();
            var payload = Object.assign(buildBasePayload(), {
                blocks: captured.blocks,
                meta: captured.meta,
                include_ai_review: Boolean(aiReviewCheckbox.checked),
                template_key: tplSelect.value || ""
            });

            postJson(structureCheckUrl, payload).then(function (res) {
                if (reqId !== structureCheckState.requestId) return;
                if (!res.httpOk || !res.data || !res.data.ok) {
                    setBoxFeedback(checkFeedbackBox, (res.data && res.data.error) || "发布前体检失败，请稍后重试。", "danger");
                    return;
                }
                structureCheckState.snapshot = captured.snapshot;
                structureCheckState.hasResult = true;
                structureCheckState.stale = false;
                structureCheckState.maybeDirty = false;
                setBoxFeedback(checkFeedbackBox, "", "");
                renderStructureCheckResult(res.data);
                // 响应返回后再次比对当前草稿，等待期间已变更则立即标为过期
                var latest = captureStructureCheckInput();
                if (latest.snapshot !== captured.snapshot) {
                    setStructureCheckStale(true);
                } else {
                    setStructureCheckStale(false);
                }
            }).catch(function () {
                if (reqId !== structureCheckState.requestId) return;
                setBoxFeedback(checkFeedbackBox, "请求发布前体检接口失败，请检查网络连接与登录状态。", "danger");
            }).finally(function () {
                if (reqId === structureCheckState.requestId) {
                    runCheckBtn.disabled = false;
                }
            });
        }

        runCheckBtn.addEventListener("click", runStructureCheck);

        // ====================================================================
        // Tab 5 事件与渲染：文章正文插图上下文注释
        // ====================================================================
        function renderSingleImageBlockCard(blkInfo) {
            var card = document.createElement("div");
            card.className = "cai-field-card cai-block-image-card";
            card.setAttribute("data-cai-image-block", blkInfo.blockId);

            var cardBlockId = blkInfo.blockId;
            var cardImageId = blkInfo.imageId;
            var lastBlockResponse = null;
            var lastBlockSnapshot = null;
            var decorativeBlankAlt = false;
            var BLOCK_CHANGED_MSG = "该插图块位置或图片已变更，请点击“重新扫描正文插图”后再操作";

            var head = document.createElement("div");
            head.className = "cai-field-card-head";
            var titleEl = document.createElement("strong");
            titleEl.className = "cai-issue-title";
            titleEl.textContent = "积木 #" + blkInfo.seqNumber + " · " + blkInfo.blockLabel +
                "（图片 #" + blkInfo.imageId + (blkInfo.imageTitle ? (" · " + blkInfo.imageTitle) : "") + "）";
            var typeBadge = document.createElement("span");
            typeBadge.className = "cai-badge";
            typeBadge.textContent = blkInfo.blockType;
            head.appendChild(titleEl);
            head.appendChild(typeBadge);
            card.appendChild(head);

            var curStateText = "当前图注：" + (blkInfo.currentCaption || "（空）");
            if (blkInfo.altField) {
                curStateText += " ｜ 当前 Alt：" + (blkInfo.currentAlt || "（空）");
            }
            var curStateEl = document.createElement("p");
            curStateEl.className = "cai-note";
            curStateEl.textContent = curStateText;
            card.appendChild(curStateEl);

            var ctxPreviewText = [];
            if (blkInfo.contextBefore) ctxPreviewText.push("前文：" + blkInfo.contextBefore.slice(-60));
            if (blkInfo.contextAfter) ctxPreviewText.push("后文：" + blkInfo.contextAfter.slice(0, 60));
            if (ctxPreviewText.length > 0) {
                var ctxEl = document.createElement("p");
                ctxEl.className = "cai-note";
                ctxEl.textContent = "已抓取语境：" + ctxPreviewText.join(" ｜ ");
                card.appendChild(ctxEl);
            }

            var instrInput = document.createElement("input");
            instrInput.type = "text";
            instrInput.maxLength = 300;
            instrInput.className = "cai-input";
            instrInput.placeholder = "可选微调指令（例如：强调步骤中的配置结果，限 300 字）";
            card.appendChild(instrInput);

            var cardFeedback = document.createElement("div");
            cardFeedback.hidden = true;
            card.appendChild(cardFeedback);

            // 卡内受限图二次确认条（遇 409 restricted_confirmation_required 时展开）
            var restrictedConfirmBox = document.createElement("div");
            restrictedConfirmBox.className = "cai-banner cai-banner--warn cai-restricted-box";
            restrictedConfirmBox.hidden = true;
            var restrictedMsg = document.createElement("p");
            restrictedMsg.className = "cai-issue-detail";
            restrictedMsg.textContent = "该图片为受限访问（restricted）素材，外发前将在内存剥离 EXIF 并缩放到 ≤1024px，绝不泄露原图与存储地址。";
            restrictedConfirmBox.appendChild(restrictedMsg);
            var confirmBtn = document.createElement("button");
            confirmBtn.type = "button";
            confirmBtn.className = "button button-small button-secondary";
            confirmBtn.textContent = "确认受限图片外发识别";
            restrictedConfirmBox.appendChild(confirmBtn);
            card.appendChild(restrictedConfirmBox);

            var btnRow = document.createElement("div");
            btnRow.className = "cai-button-row";
            var genImgBtn = document.createElement("button");
            genImgBtn.type = "button";
            genImgBtn.className = "button button-small button-primary";
            genImgBtn.textContent = "AI 生成图注与 Alt";
            var applyBlockBtn = document.createElement("button");
            applyBlockBtn.type = "button";
            applyBlockBtn.className = "button button-small button-secondary";
            applyBlockBtn.textContent = "采纳回填到该块";
            applyBlockBtn.disabled = true;
            var undoBlockBtn = document.createElement("button");
            undoBlockBtn.type = "button";
            undoBlockBtn.className = "button button-small button-secondary";
            undoBlockBtn.textContent = "撤销本次回填";
            undoBlockBtn.disabled = true;
            btnRow.appendChild(genImgBtn);
            btnRow.appendChild(applyBlockBtn);
            btnRow.appendChild(undoBlockBtn);
            card.appendChild(btnRow);

            var cardResultsBox = document.createElement("div");
            cardResultsBox.className = "cai-results-stack";
            card.appendChild(cardResultsBox);

            function invalidateCardBindingState(reasonMsg) {
                restrictedConfirmBox.hidden = true;
                lastBlockResponse = null;
                lastBlockSnapshot = null;
                decorativeBlankAlt = false;
                applyBlockBtn.disabled = true;
                undoBlockBtn.disabled = true;
                clearContainer(cardResultsBox);
                setBoxFeedback(cardFeedback, reasonMsg || BLOCK_CHANGED_MSG, "warn");
            }

            function resolveVerifiedLiveImageBlock(expectedBlockId, expectedImageId) {
                if (!expectedBlockId || !expectedImageId) return null;
                var liveItem = findLiveStreamBlockItem(bodyFieldName, expectedBlockId);
                if (!liveItem || !IMAGE_BLOCK_TYPES[liveItem.type]) return null;
                var currentImageId = readImageIdFromStreamBlockItem(liveItem);
                if (!currentImageId || currentImageId !== expectedImageId) return null;
                return liveItem;
            }

            function renderCardSuggestions(data) {
                clearContainer(cardResultsBox);
                lastBlockResponse = data;
                var suggestions = data.suggestions || {};
                decorativeBlankAlt = Boolean(suggestions.is_decorative);

                appendRuntimeMeta(cardResultsBox, data, {
                    ai: "外部视觉模型",
                    local: "本地基础占位"
                });

                var altPreviewEl = null;
                if (suggestions.is_decorative) {
                    var decoBanner = document.createElement("div");
                    decoBanner.className = "cai-banner cai-banner--warn cai-restricted-box";
                    var decoTxt = document.createElement("p");
                    decoTxt.className = "cai-issue-detail";
                    decoTxt.textContent = "AI 判定该图偏向纯装饰背景图，建议留空无障碍 Alt。" +
                        (suggestions.decorative_reason ? ("（" + suggestions.decorative_reason + "）") : "");
                    decoBanner.appendChild(decoTxt);

                    if (blkInfo.altField) {
                        var decoLabel = document.createElement("label");
                        decoLabel.className = "cai-field-check";
                        var decoCb = document.createElement("input");
                        decoCb.type = "checkbox";
                        decoCb.checked = true;
                        var decoSpan = document.createElement("span");
                        decoSpan.textContent = "作为纯装饰图（留空 Alt）";
                        decoLabel.appendChild(decoCb);
                        decoLabel.appendChild(decoSpan);
                        decoBanner.appendChild(decoLabel);
                        decoCb.addEventListener("change", function () {
                            decorativeBlankAlt = Boolean(decoCb.checked);
                            if (altPreviewEl) {
                                altPreviewEl.textContent = decorativeBlankAlt
                                    ? "（纯装饰图模式：将把该块替代文本留空）"
                                    : String(suggestions.alt_text || "（无建议内容）");
                            }
                        });
                    }
                    cardResultsBox.appendChild(decoBanner);
                }

                var capAdoptLabel = document.createElement("label");
                capAdoptLabel.className = "cai-field-check-label";
                var capAdoptCb = document.createElement("input");
                capAdoptCb.type = "checkbox";
                capAdoptCb.setAttribute("data-cai-block-adopt", "caption");
                capAdoptCb.checked = Boolean(String(suggestions.caption || "").trim());
                var capSpan = document.createElement("span");
                capSpan.textContent = blkInfo.captionField === "image_caption" ? "步骤图注（image_caption）" : "图注（caption）";
                capAdoptLabel.appendChild(capAdoptCb);
                capAdoptLabel.appendChild(capSpan);
                var capPre = document.createElement("pre");
                capPre.className = "cai-preview-text";
                capPre.textContent = String(suggestions.caption || "（无建议内容）");
                cardResultsBox.appendChild(capAdoptLabel);
                cardResultsBox.appendChild(capPre);

                if (blkInfo.altField) {
                    var altAdoptLabel = document.createElement("label");
                    altAdoptLabel.className = "cai-field-check-label";
                    var altAdoptCb = document.createElement("input");
                    altAdoptCb.type = "checkbox";
                    altAdoptCb.setAttribute("data-cai-block-adopt", "alt_text");
                    altAdoptCb.checked = Boolean(String(suggestions.alt_text || "").trim()) || decorativeBlankAlt;
                    var altSpan = document.createElement("span");
                    altSpan.textContent = "无障碍替代文本（alt_text）";
                    altAdoptLabel.appendChild(altAdoptCb);
                    altAdoptLabel.appendChild(altSpan);
                    altPreviewEl = document.createElement("pre");
                    altPreviewEl.className = "cai-preview-text";
                    altPreviewEl.textContent = decorativeBlankAlt
                        ? "（纯装饰图模式：将把该块替代文本留空）"
                        : String(suggestions.alt_text || "（无建议内容）");
                    cardResultsBox.appendChild(altAdoptLabel);
                    cardResultsBox.appendChild(altPreviewEl);
                }

                applyBlockBtn.disabled = false;
            }

            function requestBlockAnnotation(confirmed) {
                if (!imageAnnotateUrl) return;
                var verifiedItem = resolveVerifiedLiveImageBlock(cardBlockId, cardImageId);
                if (!verifiedItem) {
                    invalidateCardBindingState(BLOCK_CHANGED_MSG);
                    return;
                }
                var titleInput = document.querySelector('#id_title, [name="title"]');
                var pageTitle = titleInput ? String(titleInput.value || "").trim() : "";
                var liveScan = scanLiveImageBlocks(bodyFieldName);
                var latestInfo = null;
                for (var i = 0; i < liveScan.length; i += 1) {
                    if (liveScan[i].blockId === cardBlockId) {
                        latestInfo = liveScan[i];
                        break;
                    }
                }
                if (!latestInfo || latestInfo.imageId !== cardImageId) {
                    invalidateCardBindingState(BLOCK_CHANGED_MSG);
                    return;
                }
                var payload = Object.assign(buildBasePayload(), {
                    image_id: cardImageId,
                    page_title: pageTitle,
                    context_before: latestInfo.contextBefore,
                    context_after: latestInfo.contextAfter,
                    user_instruction: String(instrInput.value || "").trim(),
                    template_key: tplSelect.value || "",
                    confirm_restricted_outbound: Boolean(confirmed),
                    allow_external_ai: true
                });

                genImgBtn.disabled = true;
                confirmBtn.disabled = true;
                applyBlockBtn.disabled = true;
                setBoxFeedback(cardFeedback, "正在结合文章上下文生成图注与 Alt…", "ok");

                postJson(imageAnnotateUrl, payload).then(function (res) {
                    if (!resolveVerifiedLiveImageBlock(cardBlockId, cardImageId)) {
                        invalidateCardBindingState(BLOCK_CHANGED_MSG);
                        return;
                    }
                    if (res.status === 409 && res.data && res.data.code === "restricted_confirmation_required") {
                        restrictedConfirmBox.hidden = false;
                        if (res.data.message) {
                            restrictedMsg.textContent = res.data.message + "（发往外部模型前会在内存中剥离 EXIF 并缩放到 ≤1024px，绝不发原图或地址）";
                        }
                        setBoxFeedback(cardFeedback, "该受限图片需要你确认后再发往外部视觉模型。", "warn");
                        return;
                    }
                    if (!res.httpOk || !res.data || !res.data.ok) {
                        setBoxFeedback(cardFeedback, (res.data && res.data.error) || "插图注释生成失败，请稍后重试。", "danger");
                        return;
                    }
                    restrictedConfirmBox.hidden = true;
                    setBoxFeedback(cardFeedback, "", "");
                    renderCardSuggestions(res.data);
                }).catch(function () {
                    setBoxFeedback(cardFeedback, "请求插图注释接口失败，请检查网络连接与登录状态。", "danger");
                }).finally(function () {
                    genImgBtn.disabled = false;
                    confirmBtn.disabled = false;
                });
            }

            genImgBtn.addEventListener("click", function () {
                requestBlockAnnotation(false);
            });
            confirmBtn.addEventListener("click", function () {
                requestBlockAnnotation(true);
            });

            applyBlockBtn.addEventListener("click", function () {
                if (!lastBlockResponse || !lastBlockResponse.suggestions) return;
                var suggestions = lastBlockResponse.suggestions;
                var liveItem = resolveVerifiedLiveImageBlock(cardBlockId, cardImageId);
                if (!liveItem) {
                    invalidateCardBindingState(BLOCK_CHANGED_MSG);
                    return;
                }
                var snaps = [];
                var capCb = cardResultsBox.querySelector('input[data-cai-block-adopt="caption"]');
                if (capCb && capCb.checked) {
                    var beforeCap = readStreamSubFieldValue(liveItem, blkInfo.captionField);
                    var nextCap = String(suggestions.caption || "");
                    if (writeStreamSubFieldValue(liveItem, blkInfo.captionField, nextCap)) {
                        snaps.push({
                            subKey: blkInfo.captionField,
                            label: "图注",
                            before: beforeCap,
                            applied: readStreamSubFieldValue(liveItem, blkInfo.captionField)
                        });
                    }
                }
                if (blkInfo.altField) {
                    var altCb = cardResultsBox.querySelector('input[data-cai-block-adopt="alt_text"]');
                    if (altCb && altCb.checked) {
                        var beforeAlt = readStreamSubFieldValue(liveItem, blkInfo.altField);
                        var nextAlt = decorativeBlankAlt ? "" : String(suggestions.alt_text || "");
                        if (writeStreamSubFieldValue(liveItem, blkInfo.altField, nextAlt)) {
                            snaps.push({
                                subKey: blkInfo.altField,
                                label: "替代文本 Alt",
                                before: beforeAlt,
                                applied: readStreamSubFieldValue(liveItem, blkInfo.altField)
                            });
                        }
                    }
                }
                if (snaps.length > 0) {
                    lastBlockSnapshot = {
                        blockId: cardBlockId,
                        imageId: cardImageId,
                        fields: snaps
                    };
                    undoBlockBtn.disabled = false;
                    var updatedStateText = "当前图注：" + (readStreamSubFieldValue(liveItem, blkInfo.captionField) || "（空）");
                    if (blkInfo.altField) {
                        updatedStateText += " ｜ 当前 Alt：" + (readStreamSubFieldValue(liveItem, blkInfo.altField) || "（空）");
                    }
                    curStateEl.textContent = updatedStateText;
                    setBoxFeedback(cardFeedback, "已回填到本文积木 #" + blkInfo.seqNumber + "（仅更新当前文章，未修改媒体库）。", "ok");
                } else {
                    setBoxFeedback(cardFeedback, "请先勾选至少一项需要回填的图注或 Alt。", "warn");
                }
            });

            undoBlockBtn.addEventListener("click", function () {
                if (!lastBlockSnapshot) return;
                var snap = lastBlockSnapshot;
                var liveItem = resolveVerifiedLiveImageBlock(snap.blockId, snap.imageId);
                if (!liveItem) {
                    invalidateCardBindingState(BLOCK_CHANGED_MSG);
                    return;
                }
                lastBlockSnapshot = null;
                undoBlockBtn.disabled = true;
                var skipped = [];
                var restored = 0;
                snap.fields.forEach(function (f) {
                    var cur = readStreamSubFieldValue(liveItem, f.subKey);
                    if (cur !== f.applied) {
                        skipped.push(f.label);
                        return;
                    }
                    if (writeStreamSubFieldValue(liveItem, f.subKey, f.before)) {
                        restored += 1;
                    }
                });
                var updatedStateText = "当前图注：" + (readStreamSubFieldValue(liveItem, blkInfo.captionField) || "（空）");
                if (blkInfo.altField) {
                    updatedStateText += " ｜ 当前 Alt：" + (readStreamSubFieldValue(liveItem, blkInfo.altField) || "（空）");
                }
                curStateEl.textContent = updatedStateText;
                if (skipped.length > 0) {
                    var prefix = restored > 0 ? "已还原未修改项；" : "";
                    setBoxFeedback(cardFeedback, prefix + "已跳过你手动编辑过的字段：" + skipped.join("、") + "。", "warn");
                } else if (restored > 0) {
                    setBoxFeedback(cardFeedback, "已撤销本次插图回填，恢复原积木内容。", "ok");
                }
            });

            return card;
        }

        function renderImageBlocksScanner() {
            clearContainer(imageListBox);
            var blocks = scanLiveImageBlocks(bodyFieldName);
            if (blocks.length === 0) {
                var emptyBanner = document.createElement("div");
                emptyBanner.className = "cai-banner";
                emptyBanner.textContent = "当前正文暂未检测到已选图片的插图积木（支持「图片」、「图文并排」和「操作步骤」配图）。请先在正文中插入并选择图片后点击「重新扫描正文插图」。";
                imageListBox.appendChild(emptyBanner);
                return;
            }
            blocks.forEach(function (blkInfo) {
                imageListBox.appendChild(renderSingleImageBlockCard(blkInfo));
            });
        }

        rescanImagesBtn.addEventListener("click", renderImageBlocksScanner);
    }

    function bootstrapAssistant() {
        var routeCtx = parseEditorRoute(window.location.pathname);
        if (!routeCtx) return;
        var cfg = getConfig();
        if (!cfg.bootstrapUrl || typeof window.fetch !== "function") return;

        var params = new window.URLSearchParams();
        if (routeCtx.mode === "edit") {
            params.set("page_id", String(routeCtx.pageId));
        } else {
            params.set("parent_id", String(routeCtx.parentId));
            params.set("app_label", routeCtx.appLabel);
            params.set("model", routeCtx.model);
        }

        window.fetch(cfg.bootstrapUrl + "?" + params.toString(), {
            method: "GET",
            credentials: "same-origin",
            headers: { "Accept": "application/json" }
        }).then(function (resp) {
            if (!resp.ok) return null;
            return resp.json();
        }).then(function (data) {
            if (!data || data.supported !== true) return;
            mountAssistantUI(routeCtx, data);
        }).catch(function () {
            // 探测失败静默忽略，不影响页面正常编辑
        });
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = {
            STUDY_ISSUE_CATEGORIES: STUDY_ISSUE_CATEGORIES,
            STRUCTURE_FIELD_LABELS: STRUCTURE_FIELD_LABELS,
            isStudyCheckCategory: isStudyCheckCategory,
            isStudyCheckIssue: isStudyCheckIssue,
            isValidStructureTarget: isValidStructureTarget,
            getLocateButtonLabel: getLocateButtonLabel,
            partitionStructureCheckIssues: partitionStructureCheckIssues,
            formatStructureIssueLocation: formatStructureIssueLocation,
            createStructureCheckRenderer: createStructureCheckRenderer,
            normalizeAnalyticsOperationsUrl: normalizeAnalyticsOperationsUrl,
            createWorkbenchQuickEntry: createWorkbenchQuickEntry
        };
    }

    if (document) {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", bootstrapAssistant);
        } else {
            bootstrapAssistant();
        }
    }
})(typeof window !== "undefined" ? window : globalThis, typeof document !== "undefined" ? document : null);
