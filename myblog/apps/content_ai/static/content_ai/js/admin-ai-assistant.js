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
        if (btype === "markdown" || btype === "markdown_block" || btype === "md") {
            return String(rawValue || "").replace(UPLOAD_TOKEN_RE, "");
        }
        if (btype === "rich_text" || btype === "richtext" || btype === "paragraph") {
            return draftailJsonToText(rawValue);
        }
        if (rawValue && typeof rawValue === "object" && !Array.isArray(rawValue)) {
            var out = {};
            Object.keys(rawValue).forEach(function (k) {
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

    function getStreamFieldRootBlock(fieldName) {
        var rootEl = document.getElementById(fieldName + "-root");
        if (rootEl && rootEl.rootBlock && typeof rootEl.rootBlock.getValue === "function") {
            return rootEl.rootBlock;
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

    function mountAssistantUI(routeCtx, bootstrapData) {
        var cfg = getConfig();
        var adapter = bootstrapData.adapter || {};
        var templates = bootstrapData.templates || [];
        var defaultTpl = bootstrapData.default_template || {};
        var aiStatus = bootstrapData.ai_status || {};
        var lastSnapshot = null;
        var lastResponse = null;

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
        drawerTitle.textContent = "AI 创作助手 · " + (adapter.label || "页面元数据");
        titleWrap.appendChild(drawerTitle);
        drawerHeader.appendChild(titleWrap);

        var closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "button button-small button-secondary";
        closeBtn.textContent = "关闭";
        drawerHeader.appendChild(closeBtn);
        panel.appendChild(drawerHeader);

        // Body
        var drawerBody = document.createElement("div");
        drawerBody.className = "cai-drawer-body";
        panel.appendChild(drawerBody);

        // AI 运行状态区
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
        if (!aiStatus.external_enabled && aiStatus.reason) {
            var reasonEl = document.createElement("p");
            reasonEl.className = "cai-note cai-note--block";
            reasonEl.textContent = aiStatus.reason;
            statusSection.appendChild(reasonEl);
        }
        drawerBody.appendChild(statusSection);

        // 模板选择与临时微调指令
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

        drawerBody.appendChild(controlSection);

        // 消息提示与建议预览容器
        var feedbackBox = document.createElement("div");
        feedbackBox.hidden = true;
        drawerBody.appendChild(feedbackBox);

        var resultsBox = document.createElement("div");
        resultsBox.className = "cai-results-stack";
        drawerBody.appendChild(resultsBox);

        // Footer
        var drawerFooter = document.createElement("div");
        drawerFooter.className = "cai-drawer-footer";
        var footerNote = document.createElement("p");
        footerNote.className = "cai-note";
        footerNote.textContent = "采纳回填仅修改当前编辑界面，不会自动保存或发布；请核对后手动点击保存草稿或发布。";
        drawerFooter.appendChild(footerNote);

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
        panel.appendChild(drawerFooter);

        document.body.appendChild(backdrop);

        function openDrawer() {
            backdrop.classList.add("is-open");
            backdrop.setAttribute("aria-hidden", "false");
            closeBtn.focus();
        }

        function closeDrawer() {
            backdrop.classList.remove("is-open");
            backdrop.setAttribute("aria-hidden", "true");
            triggerBtn.focus();
        }

        function setFeedback(text, tone) {
            if (!text) {
                feedbackBox.hidden = true;
                feedbackBox.textContent = "";
                return;
            }
            feedbackBox.hidden = false;
            feedbackBox.className = "cai-banner" + (tone ? " cai-banner--" + tone : "");
            feedbackBox.textContent = text;
        }

        function clearResults() {
            while (resultsBox.firstChild) {
                resultsBox.removeChild(resultsBox.firstChild);
            }
        }

        function renderSuggestions(data) {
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
                    var tagsCheckbox = document.createElement("input");
                    tagsCheckbox.type = "checkbox";
                    tagsCheckbox.setAttribute("data-cai-adopt-field", fname);
                    tagsCheckbox.checked = matchedTags.length > 0;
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
                            var lbl = document.createElement("label");
                            lbl.className = "cai-tag-option";
                            var cb = document.createElement("input");
                            cb.type = "checkbox";
                            cb.checked = true;
                            cb.value = tagName;
                            cb.setAttribute("data-cai-tag-item", "matched");
                            var sp = document.createElement("span");
                            sp.textContent = tagName;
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
                    gNewTitle.textContent = "AI 建议新词（默认不勾选，可按需手动勾选）";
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
                            var lbl = document.createElement("label");
                            lbl.className = "cai-tag-option cai-tag-option--new";
                            var cb = document.createElement("input");
                            cb.type = "checkbox";
                            cb.checked = false;
                            cb.value = tagName;
                            cb.setAttribute("data-cai-tag-item", "new");
                            var sp = document.createElement("span");
                            sp.textContent = tagName;
                            lbl.appendChild(cb);
                            lbl.appendChild(sp);
                            newWrap.appendChild(lbl);
                        });
                    }
                    gNew.appendChild(newWrap);
                    card.appendChild(gNew);
                    resultsBox.appendChild(card);
                    return;
                }

                if (spec.kind === "streamfield_single_markdown" && spec.overwrite_policy === "insert_when_empty_else_preview") {
                    var isEmpty = isStreamFieldEmpty(fname);
                    var sfCheckbox = document.createElement("input");
                    sfCheckbox.type = "checkbox";
                    sfCheckbox.setAttribute("data-cai-adopt-field", fname);
                    sfCheckbox.checked = isEmpty && Boolean(val);
                    sfCheckbox.disabled = !isEmpty || !val;
                    checkLabel.appendChild(sfCheckbox);
                    var sfTitle = document.createElement("span");
                    sfTitle.textContent = spec.label || fname;
                    checkLabel.appendChild(sfTitle);
                    head.appendChild(checkLabel);

                    var copySfBtn = document.createElement("button");
                    copySfBtn.type = "button";
                    copySfBtn.className = "button button-small button-secondary";
                    copySfBtn.textContent = "一键复制";
                    copySfBtn.addEventListener("click", function () {
                        copyTextToClipboard(String(val || ""), copySfBtn);
                    });
                    head.appendChild(copySfBtn);
                    card.appendChild(head);

                    var policyHint = document.createElement("div");
                    policyHint.className = isEmpty ? "cai-note" : "cai-banner cai-banner--warn";
                    policyHint.textContent = isEmpty
                        ? "当前简介为空，勾选采纳后将自动新增 Markdown 简介块。"
                        : "简介非空，为防误删原块一期仅提供对比预览与一键复制。";
                    card.appendChild(policyHint);

                    var sfPre = document.createElement("pre");
                    sfPre.className = "cai-preview-text";
                    sfPre.textContent = String(val || "（无建议内容）");
                    card.appendChild(sfPre);
                    resultsBox.appendChild(card);
                    return;
                }

                // 普通字段：text / textarea / choice / integer
                var cb = document.createElement("input");
                cb.type = "checkbox";
                cb.setAttribute("data-cai-adopt-field", fname);
                cb.checked = val !== undefined && val !== null && String(val).trim() !== "";
                checkLabel.appendChild(cb);
                var titleSpan = document.createElement("span");
                titleSpan.textContent = spec.label || fname;
                checkLabel.appendChild(titleSpan);
                head.appendChild(checkLabel);

                var copyBtn = document.createElement("button");
                copyBtn.type = "button";
                copyBtn.className = "button button-small button-secondary";
                copyBtn.textContent = "一键复制";
                copyBtn.addEventListener("click", function () {
                    copyTextToClipboard(String(val !== undefined && val !== null ? val : ""), copyBtn);
                });
                head.appendChild(copyBtn);
                card.appendChild(head);

                var previewEl = document.createElement("pre");
                previewEl.className = "cai-preview-text";
                if (spec.kind === "choice") {
                    previewEl.textContent = formatChoiceLabel(spec, val);
                } else {
                    previewEl.textContent = String(val !== undefined && val !== null ? val : "（无建议内容）");
                }
                card.appendChild(previewEl);
                resultsBox.appendChild(card);
            });

            applyBtn.disabled = false;
        }

        function handleGenerate() {
            if (!cfg.generateUrl) return;
            var blocks = collectLiveSourceBlocks(adapter.source_fields);
            if (!blocks || blocks.length === 0) {
                setFeedback("当前编辑器正文积木为空，请先输入正文内容后再生成 AI 建议。", "warn");
                return;
            }

            generateBtn.disabled = true;
            applyBtn.disabled = true;
            setFeedback("正在提取正文摘要并生成元数据建议…", "ok");

            var payload = {
                type_key: adapter.type_key,
                template_key: tplSelect.value || "",
                user_instruction: (instrInput.value || "").trim(),
                allow_new_tags: Boolean(allowNewCheckbox.checked),
                allow_external_ai: true,
                blocks: blocks
            };
            if (routeCtx.mode === "edit") {
                payload.page_id = routeCtx.pageId;
            } else {
                payload.parent_id = routeCtx.parentId;
                payload.app_label = routeCtx.appLabel;
                payload.model = routeCtx.model;
            }

            window.fetch(cfg.generateUrl, {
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
                    return { httpOk: resp.ok, data: data };
                });
            }).then(function (res) {
                if (!res.httpOk || !res.data || !res.data.ok) {
                    setFeedback((res.data && res.data.error) || "生成建议失败，请稍后重试。", "danger");
                    return;
                }
                setFeedback("", "");
                renderSuggestions(res.data);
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

            targetFields.forEach(function (spec) {
                var fname = spec.field_name;
                var adoptCb = resultsBox.querySelector('input[data-cai-adopt-field="' + fname + '"]');
                if (!adoptCb || !adoptCb.checked || adoptCb.disabled) return;

                if (fname === "tags" || spec.kind === "tags") {
                    var tagEl = findFieldElement(spec);
                    if (!tagEl) return;
                    var card = resultsBox.querySelector('[data-cai-field-card="' + fname + '"]');
                    var selectedTags = [];
                    if (card) {
                        card.querySelectorAll('input[data-cai-tag-item]:checked').forEach(function (cb) {
                            if (cb.value) selectedTags.push(cb.value);
                        });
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
                    if (!isStreamFieldEmpty(fname)) return;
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
                var beforeVal = String(targetEl.value !== undefined && targetEl.value !== null ? targetEl.value : "");
                var shouldSyncNewSlug = false;
                var slugEl = null;
                if (fname === "title" && routeCtx.mode === "create") {
                    slugEl = document.querySelector("#id_slug");
                    if (slugEl && !String(slugEl.value || "").trim()) {
                        shouldSyncNewSlug = true;
                        // 先派发 focus 触发 Wagtail 8.1 原生 w-sync#check，允许后续由 title 自动推导新建页 slug
                        targetEl.dispatchEvent(new Event("focus", { bubbles: true }));
                    }
                }
                targetEl.value = String(nextVal);
                targetEl.dispatchEvent(new Event("input", { bubbles: true }));
                if (shouldSyncNewSlug) {
                    targetEl.dispatchEvent(new Event("keyup", { bubbles: true }));
                }
                targetEl.dispatchEvent(new Event("change", { bubbles: true }));
                if (shouldSyncNewSlug) {
                    targetEl.dispatchEvent(new Event("blur", { bubbles: true }));
                }
                snapshotItems.push({
                    kind: "input",
                    fieldName: fname,
                    label: spec.label || fname,
                    el: targetEl,
                    before: beforeVal,
                    applied: String(targetEl.value !== undefined && targetEl.value !== null ? targetEl.value : ""),
                    syncedNewSlug: shouldSyncNewSlug,
                    slugEl: slugEl
                });
                appliedCount += 1;
            });

            if (appliedCount > 0) {
                lastSnapshot = snapshotItems;
                undoBtn.disabled = false;
                setFeedback("已回填 " + appliedCount + " 个字段到当前编辑界面（尚未保存，请核对后手动保存草稿或发布）。", "ok");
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
        closeBtn.addEventListener("click", closeDrawer);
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

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bootstrapAssistant);
    } else {
        bootstrapAssistant();
    }
})(window, document);
