/**
 * Wagtail 8.1 媒体库图片 AI 辅助注释脚本 (admin-ai-image.js)
 *
 * 严格约束：
 * 1. 先探测 GET statusUrl（无 image_id 时全局缓存 statusPromise）；仅当 supported===true 时激活，
 *    支持独立页 /admin/images/<id>/、/admin/images/add/、/admin/images/multiple/add/
 *    以及全后台任意页面弹出的 Wagtail 图片选择器「上传」弹窗（Image Chooser Modal）；
 * 2. 100% 纯 DOM API（document.createElement + textContent），严禁拼接或注入原生 HTML 字符串；
 * 3. 受限图片（restricted）外发前提供明确的人工二次确认交互（兼容 HTTP 409 restricted_confirmation_required）；
 * 4. 采纳回填保留完整前后快照（含 title/description/tags/caption），支持冲突感知「撤销本次回填」，绝不自动提交表单；
 * 5. 弹窗内字段定位严格限定在当前 formEl 作用域内，绝不误改宿主页面字段。
 */
(function (window, document) {
    "use strict";

    var cardSeq = 0;
    var defaultStatusPromise = null;
    var chooserObserverStarted = false;

    function getConfig() {
        return window.CONTENT_AI_IMAGE_CONFIG || {};
    }

    function parseImageRoute(pathname) {
        var path = String(pathname || window.location.pathname || "");
        var editMatch = path.match(/(?:^|\/)images\/(\d+)\/?$/);
        if (editMatch) {
            return {
                mode: "edit",
                imageId: parseInt(editMatch[1], 10)
            };
        }
        if (/(?:^|\/)images\/add\/?$/.test(path)) {
            return { mode: "add" };
        }
        if (/(?:^|\/)images\/multiple\/add\/?$/.test(path)) {
            return { mode: "multiple" };
        }
        return null;
    }

    function getCsrfToken(scopeForm) {
        var inp = (scopeForm && scopeForm.querySelector('input[name="csrfmiddlewaretoken"]')) ||
            document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (inp && inp.value) return inp.value;
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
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

    function clearContainer(el) {
        while (el.firstChild) {
            el.removeChild(el.firstChild);
        }
    }

    function setFeedback(boxEl, text, tone) {
        if (!text) {
            boxEl.hidden = true;
            boxEl.textContent = "";
            return;
        }
        boxEl.hidden = false;
        boxEl.className = "cai-banner" + (tone ? " cai-banner--" + tone : "");
        boxEl.textContent = text;
    }

    function copyTextToClipboard(text, btnEl) {
        var origLabel = btnEl.textContent;
        function markCopied() {
            btnEl.textContent = "已复制";
            window.setTimeout(function () {
                btnEl.textContent = origLabel;
            }, 1600);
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

    function formatVisionBadgeText(visionStatus) {
        if (visionStatus && visionStatus.external_enabled) {
            var parts = [];
            if (visionStatus.channel_name) parts.push(visionStatus.channel_name);
            if (visionStatus.model_name) parts.push(visionStatus.model_name);
            return parts.length > 0
                ? ("视觉模型已就绪 · " + parts.join(" / "))
                : "视觉模型已就绪";
        }
        return "当前未开启视觉识图（将走本地占位）";
    }

    function findImageFormField(form, fieldName, prefix) {
        if (!form) return null;
        if (prefix) {
            var prefixed = form.querySelector('[name="' + prefix + "-" + fieldName + '"]');
            if (prefixed) return prefixed;
        }
        var direct = form.querySelector('[name="' + fieldName + '"]');
        if (direct) return direct;
        var suffixed = form.querySelector('[name$="-' + fieldName + '"]');
        if (suffixed) return suffixed;
        return form.querySelector("#id_" + fieldName);
    }

    function findImageFileField(form, prefix) {
        if (!form) return null;
        if (prefix) {
            var prefixed = form.querySelector('input[type="file"][name="' + prefix + '-file"]');
            if (prefixed) return prefixed;
        }
        return form.querySelector('input[type="file"][name="file"]') ||
            form.querySelector('input[type="file"][name$="-file"]') ||
            form.querySelector('input[type="file"]');
    }

    function findImageCollectionField(form, prefix) {
        if (!form) return null;
        if (prefix) {
            var prefixed = form.querySelector('select[name="' + prefix + '-collection"]');
            if (prefixed) return prefixed;
        }
        return form.querySelector('select[name="collection"]') ||
            form.querySelector('select[name$="-collection"]') ||
            form.querySelector("select#id_collection");
    }

    function detectFormFieldPrefix(form) {
        if (!form) return "";
        var titleField = form.querySelector('[name$="-title"]');
        if (titleField && titleField.name && titleField.name.endsWith("-title")) {
            return titleField.name.slice(0, -"-title".length);
        }
        var fileField = form.querySelector('input[type="file"][name$="-file"]');
        if (fileField && fileField.name && fileField.name.endsWith("-file")) {
            return fileField.name.slice(0, -"-file".length);
        }
        return "";
    }

    function normalizeTagList(rawList) {
        if (!Array.isArray(rawList)) return [];
        var out = [];
        var seen = {};
        rawList.forEach(function (item) {
            var t = String(item == null ? "" : item).trim();
            if (!t) return;
            var key = t.toLowerCase();
            if (seen[key]) return;
            seen[key] = true;
            out.push(t);
        });
        return out;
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
        var clean = normalizeTagList(tagsList);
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

    function areStringArraysEqual(a, b) {
        if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
        for (var i = 0; i < a.length; i += 1) {
            if (String(a[i]) !== String(b[i])) return false;
        }
        return true;
    }

    function insertCardAtFormTop(form, card, titleEl) {
        if (!form) return;
        var fieldsList = form.querySelector("ul.fields");
        if (fieldsList && fieldsList.parentNode) {
            fieldsList.parentNode.insertBefore(card, fieldsList);
            return;
        }
        var firstWrap = (titleEl && titleEl.closest("[data-field-wrapper], .w-field")) ||
            form.querySelector("[data-field-wrapper], .w-field");
        if (firstWrap && firstWrap.parentNode) {
            firstWrap.parentNode.insertBefore(card, firstWrap);
            return;
        }
        if (titleEl) {
            var liWrap = titleEl.closest("li");
            if (liWrap && liWrap.parentNode) {
                if (liWrap.parentNode.tagName === "UL" && liWrap.parentNode.parentNode) {
                    liWrap.parentNode.parentNode.insertBefore(card, liWrap.parentNode);
                } else {
                    liWrap.parentNode.insertBefore(card, liWrap);
                }
                return;
            }
        }
        form.insertBefore(card, form.firstChild);
    }

    function buildImageAssistantCard(options) {
        var cfg = getConfig();
        var annotateUrl = cfg.annotateUrl || "";
        var form = options.form;
        var mode = options.mode; // "edit" | "add" | "multiple" | "chooser"
        var imageId = options.imageId || null;
        var fieldPrefix = options.fieldPrefix || "";
        var visionStatus = options.visionStatus || {};
        var imageVisibility = options.imageVisibility || "";
        var mountedFlag = form ? form.getAttribute("data-cai-image-mounted") : "";

        if (!form || !annotateUrl || mountedFlag === "1" || mountedFlag === "true") {
            return null;
        }
        form.setAttribute("data-cai-image-mounted", "1");
        cardSeq += 1;

        var lastResponse = null;
        var lastSnapshot = null;
        var decorativeBlankAlt = false;
        var lastPromptMessage = "";

        var card = document.createElement("section");
        card.className = "cai-card cai-image-card";
        card.setAttribute("data-cai-image-assistant", "true");
        card.setAttribute("aria-label", "AI 图片注释助手 · 标题、描述、标签与图注");

        // Header
        var head = document.createElement("div");
        head.className = "cai-card-head";
        var titleWrap = document.createElement("div");
        titleWrap.className = "cai-drawer-title-wrap";
        titleWrap.appendChild(createSparkIcon());
        var titleEl = document.createElement("h3");
        titleEl.className = "cai-card-title";
        titleEl.textContent = "AI 图片注释助手 · 标题、描述、标签与图注";
        titleWrap.appendChild(titleEl);
        head.appendChild(titleWrap);

        var statusBadge = document.createElement("span");
        statusBadge.className = "cai-badge " + (visionStatus.external_enabled ? "cai-badge--ok" : "cai-badge--warn");
        statusBadge.textContent = formatVisionBadgeText(visionStatus);
        head.appendChild(statusBadge);
        card.appendChild(head);

        if (!visionStatus.external_enabled && visionStatus.reason) {
            var statusReason = document.createElement("p");
            statusReason.className = "cai-note";
            statusReason.textContent = visionStatus.reason + " 点击下方按钮仍可生成本地基础占位提示。";
            card.appendChild(statusReason);
        }

        // 受限图片安全确认条（RESTRICTED 或无 imageId 的新建上传页默认受限且开启外部视觉模型时可见，或遇 409 自动展开）
        var isRestrictedTarget = !imageId || imageVisibility === "restricted";
        var restrictedBox = document.createElement("div");
        restrictedBox.className = "cai-banner cai-banner--warn cai-restricted-box";
        var shouldShowRestrictedHint = Boolean(
            isRestrictedTarget &&
            visionStatus.external_enabled
        );
        restrictedBox.hidden = !shouldShowRestrictedHint;

        var restrictedDesc = document.createElement("p");
        restrictedDesc.className = "cai-issue-detail";
        restrictedDesc.textContent = imageId
            ? "该图片当前为受限访问（restricted）私有素材。发往外部视觉模型前，系统会在内存中剥离 EXIF/GPS 等元数据并等比缩放到 ≤1024px 内存图，绝不发送原图或存储地址。"
            : "新上传图片在媒体库默认按受限访问（restricted）保存。发往外部视觉模型前，系统会在内存中剥离 EXIF/GPS 等元数据并等比缩放到 ≤1024px 内存图，绝不发送原图或存储地址。";
        restrictedBox.appendChild(restrictedDesc);

        var restrictedActions = document.createElement("div");
        restrictedActions.className = "cai-button-row";
        var confirmCheckLabel = document.createElement("label");
        confirmCheckLabel.className = "cai-field-check";
        var confirmCheckbox = document.createElement("input");
        confirmCheckbox.type = "checkbox";
        confirmCheckbox.setAttribute("data-cai-confirm-restricted", "true");
        confirmCheckbox.checked = false;
        var confirmSpan = document.createElement("span");
        confirmSpan.textContent = "我已知晓，确认外发识别";
        confirmCheckLabel.appendChild(confirmCheckbox);
        confirmCheckLabel.appendChild(confirmSpan);
        restrictedActions.appendChild(confirmCheckLabel);

        var confirmSendBtn = document.createElement("button");
        confirmSendBtn.type = "button";
        confirmSendBtn.className = "button button-small button-secondary";
        confirmSendBtn.textContent = "我已知晓，确认外发识别";
        restrictedActions.appendChild(confirmSendBtn);
        restrictedBox.appendChild(restrictedActions);
        card.appendChild(restrictedBox);

        // 微调指令与生成按钮
        var instrField = document.createElement("div");
        instrField.className = "cai-field cai-note--block";
        var instrInputId = "cai-img-instr-" + (imageId ? String(imageId) : mode) + "-" + String(cardSeq);
        var instrLabel = document.createElement("label");
        instrLabel.setAttribute("for", instrInputId);
        instrLabel.textContent = "可选微调指令（上限 300 字）";
        var instrInput = document.createElement("input");
        instrInput.id = instrInputId;
        instrInput.type = "text";
        instrInput.maxLength = 300;
        instrInput.className = "cai-input";
        instrInput.placeholder = "例如：突出截图中的关键参数、报错信息或图表结论";
        instrField.appendChild(instrLabel);
        instrField.appendChild(instrInput);
        card.appendChild(instrField);

        var actionRow = document.createElement("div");
        actionRow.className = "cai-button-row";
        var generateBtn = document.createElement("button");
        generateBtn.type = "button";
        generateBtn.className = "button button-primary";
        generateBtn.textContent = "AI 生成标题、描述、标签与图注";
        actionRow.appendChild(generateBtn);
        card.appendChild(actionRow);

        var feedbackBox = document.createElement("div");
        feedbackBox.hidden = true;
        feedbackBox.className = "cai-banner cai-note--block";
        card.appendChild(feedbackBox);

        var resultsBox = document.createElement("div");
        resultsBox.className = "cai-results-stack cai-note--block";
        card.appendChild(resultsBox);

        // 底部采纳回填 & 撤销栏
        var footerBar = document.createElement("div");
        footerBar.className = "cai-button-row cai-note--block";
        footerBar.hidden = true;
        var applyBtn = document.createElement("button");
        applyBtn.type = "button";
        applyBtn.className = "button button-primary";
        applyBtn.textContent = "采纳回填";
        applyBtn.disabled = true;

        var undoBtn = document.createElement("button");
        undoBtn.type = "button";
        undoBtn.className = "button button-secondary";
        undoBtn.textContent = "撤销本次回填";
        undoBtn.disabled = true;

        var footerHint = document.createElement("span");
        footerHint.className = "cai-note";
        footerHint.textContent = "回填仅修改当前表单输入，请核对后手动点击保存。";

        footerBar.appendChild(applyBtn);
        footerBar.appendChild(undoBtn);
        footerBar.appendChild(footerHint);
        card.appendChild(footerBar);

        function renderResults(data) {
            clearContainer(resultsBox);
            lastResponse = data;
            var suggestions = data.suggestions || {};
            decorativeBlankAlt = Boolean(suggestions.is_decorative);

            var warnings = Array.isArray(data.warnings) ? data.warnings : [];
            if (warnings.length > 0) {
                var warnBanner = document.createElement("div");
                warnBanner.className = "cai-banner cai-banner--warn";
                warnBanner.textContent = warnings.join(" ");
                resultsBox.appendChild(warnBanner);
            }

            var rt = data.runtime || {};
            var stats = data.image_stats || {};
            var metaText = "生成来源：" + (data.source === "ai" ? "外部视觉模型" : "本地基础占位");
            if (rt.channel_name || rt.model_name) {
                metaText += " · " + [rt.channel_name, rt.model_name].filter(Boolean).join(" / ");
            }
            if (stats.original_width && stats.original_height) {
                metaText += " · 原图 " + stats.original_width + "×" + stats.original_height;
            }
            if (rt.latency_ms) {
                metaText += " · 耗时 " + rt.latency_ms + " ms";
            }
            var metaEl = document.createElement("div");
            metaEl.className = "cai-note";
            metaEl.textContent = metaText;
            resultsBox.appendChild(metaEl);

            var descPreviewEl = null;

            if (suggestions.is_decorative) {
                var decoBanner = document.createElement("div");
                decoBanner.className = "cai-banner cai-banner--warn cai-restricted-box";
                var decoText = document.createElement("p");
                decoText.className = "cai-issue-detail";
                decoText.textContent = "AI 判定该图偏向纯装饰背景图，建议留空无障碍 Alt。" +
                    (suggestions.decorative_reason ? ("（原因：" + suggestions.decorative_reason + "）") : "");
                decoBanner.appendChild(decoText);

                var decoToggleLabel = document.createElement("label");
                decoToggleLabel.className = "cai-field-check";
                var decoToggle = document.createElement("input");
                decoToggle.type = "checkbox";
                decoToggle.checked = true;
                decoToggle.setAttribute("data-cai-decorative-toggle", "true");
                var decoSpan = document.createElement("span");
                decoSpan.textContent = "作为纯装饰图（留空 Alt）";
                decoToggleLabel.appendChild(decoToggle);
                decoToggleLabel.appendChild(decoSpan);
                decoBanner.appendChild(decoToggleLabel);
                resultsBox.appendChild(decoBanner);

                decoToggle.addEventListener("change", function () {
                    decorativeBlankAlt = Boolean(decoToggle.checked);
                    if (descPreviewEl) {
                        descPreviewEl.textContent = decorativeBlankAlt
                            ? "（已启用纯装饰图模式：采纳回填时将把无障碍 Alt 留空）"
                            : String(suggestions.description || "（无建议内容）");
                    }
                });
            }

            var fieldSpecs = [
                { key: "title", label: "建议标题（title）" },
                { key: "description", label: "无障碍 Alt 描述（description）" },
                { key: "caption", label: "媒体库图注（caption）" }
            ];

            fieldSpecs.forEach(function (spec) {
                var targetInput = findImageFormField(form, spec.key, fieldPrefix);
                var rawVal = String(suggestions[spec.key] || "");

                var fCard = document.createElement("div");
                fCard.className = "cai-field-card";
                var fHead = document.createElement("div");
                fHead.className = "cai-field-card-head";

                var cLabel = document.createElement("label");
                cLabel.className = "cai-field-check-label";
                var cb = document.createElement("input");
                cb.type = "checkbox";
                cb.setAttribute("data-cai-img-adopt", spec.key);
                cb.disabled = !targetInput;
                cb.checked = Boolean(targetInput) && (Boolean(rawVal.trim()) || (spec.key === "description" && decorativeBlankAlt));
                var cSpan = document.createElement("span");
                cSpan.textContent = spec.label + (targetInput ? "" : "（当前精简表单无此输入框）");
                cLabel.appendChild(cb);
                cLabel.appendChild(cSpan);
                fHead.appendChild(cLabel);

                var copyBtn = document.createElement("button");
                copyBtn.type = "button";
                copyBtn.className = "button button-small button-secondary";
                copyBtn.textContent = "一键复制";
                copyBtn.addEventListener("click", function () {
                    var toCopy = (spec.key === "description" && decorativeBlankAlt) ? "" : rawVal;
                    copyTextToClipboard(toCopy, copyBtn);
                });
                fHead.appendChild(copyBtn);
                fCard.appendChild(fHead);

                var pre = document.createElement("pre");
                pre.className = "cai-preview-text";
                if (spec.key === "description" && decorativeBlankAlt) {
                    pre.textContent = "（已启用纯装饰图模式：采纳回填时将把无障碍 Alt 留空）";
                } else {
                    pre.textContent = rawVal || "（无建议内容）";
                }
                if (spec.key === "description") {
                    descPreviewEl = pre;
                }
                fCard.appendChild(pre);
                resultsBox.appendChild(fCard);
            });

            // 图片标签（tags）：按「站内已有标签」与「AI 建议新词」分组展示，均默认勾选
            var tagInput = findImageFormField(form, "tags", fieldPrefix);
            var hasSplitTags = Array.isArray(data.matched_tags) || Array.isArray(data.suggested_new_tags);
            var matchedTags = normalizeTagList(data.matched_tags);
            var rawNewTags = hasSplitTags
                ? normalizeTagList(data.suggested_new_tags)
                : normalizeTagList(suggestions.tags);
            if (hasSplitTags && matchedTags.length === 0 && rawNewTags.length === 0 && Array.isArray(suggestions.tags)) {
                rawNewTags = normalizeTagList(suggestions.tags);
            }
            var matchedKeyMap = {};
            matchedTags.forEach(function (t) { matchedKeyMap[t.toLowerCase()] = true; });
            var newTags = rawNewTags.filter(function (t) { return !matchedKeyMap[t.toLowerCase()]; });

            var tagsCard = document.createElement("div");
            tagsCard.className = "cai-field-card";
            tagsCard.setAttribute("data-cai-img-field-card", "tags");

            var tagsHead = document.createElement("div");
            tagsHead.className = "cai-field-card-head";
            var tagsAdoptLabel = document.createElement("label");
            tagsAdoptLabel.className = "cai-field-check-label";
            var tagsAdoptCb = document.createElement("input");
            tagsAdoptCb.type = "checkbox";
            tagsAdoptCb.setAttribute("data-cai-img-adopt", "tags");
            tagsAdoptCb.disabled = !tagInput;
            tagsAdoptCb.checked = Boolean(tagInput) && (matchedTags.length > 0 || newTags.length > 0);
            var tagsAdoptSpan = document.createElement("span");
            tagsAdoptSpan.textContent = "图片标签（tags）" + (tagInput ? "" : "（当前精简表单无此输入框）");
            tagsAdoptLabel.appendChild(tagsAdoptCb);
            tagsAdoptLabel.appendChild(tagsAdoptSpan);
            tagsHead.appendChild(tagsAdoptLabel);

            var copyTagsBtn = document.createElement("button");
            copyTagsBtn.type = "button";
            copyTagsBtn.className = "button button-small button-secondary";
            copyTagsBtn.textContent = "一键复制";
            copyTagsBtn.addEventListener("click", function () {
                var picked = [];
                tagsCard.querySelectorAll('input[data-cai-img-tag-item]:checked').forEach(function (cb) {
                    if (cb.value) picked.push(cb.value);
                });
                copyTextToClipboard(picked.join(", "), copyTagsBtn);
            });
            tagsHead.appendChild(copyTagsBtn);
            tagsCard.appendChild(tagsHead);

            function appendTagGroup(titleText, tagItems, itemKind, emptyText, isNewGroup) {
                var group = document.createElement("div");
                group.className = "cai-tag-group";
                var groupTitle = document.createElement("div");
                groupTitle.className = "cai-tag-group-title";
                groupTitle.textContent = titleText;
                group.appendChild(groupTitle);
                var listWrap = document.createElement("div");
                listWrap.className = "cai-tag-list";
                if (tagItems.length === 0) {
                    var emptyEl = document.createElement("span");
                    emptyEl.className = "cai-note";
                    emptyEl.textContent = emptyText;
                    listWrap.appendChild(emptyEl);
                } else {
                    tagItems.forEach(function (tagName) {
                        var optLabel = document.createElement("label");
                        optLabel.className = "cai-tag-option" + (isNewGroup ? " cai-tag-option--new" : "");
                        var cb = document.createElement("input");
                        cb.type = "checkbox";
                        cb.checked = true;
                        cb.value = tagName;
                        cb.setAttribute("data-cai-img-tag-item", itemKind);
                        var sp = document.createElement("span");
                        sp.textContent = tagName;
                        optLabel.appendChild(cb);
                        optLabel.appendChild(sp);
                        listWrap.appendChild(optLabel);
                    });
                }
                group.appendChild(listWrap);
                tagsCard.appendChild(group);
            }

            appendTagGroup(
                "站内已有标签（默认勾选）",
                matchedTags,
                "matched",
                "未命中站内已有标签。",
                false
            );
            appendTagGroup(
                "AI 建议新词（默认勾选，可按需取消）",
                newTags,
                "new",
                "无额外建议新词。",
                true
            );
            resultsBox.appendChild(tagsCard);

            footerBar.hidden = false;
            applyBtn.disabled = false;
        }

        if (!imageId) {
            var uploadFileInput = findImageFileField(form, fieldPrefix);
            if (uploadFileInput) {
                uploadFileInput.addEventListener("change", function () {
                    // 切换待上传本地文件时重置外发确认态与旧建议，防止沿用上一张图的确认授权
                    confirmCheckbox.checked = false;
                    lastResponse = null;
                    lastSnapshot = null;
                    decorativeBlankAlt = false;
                    applyBtn.disabled = true;
                    undoBtn.disabled = true;
                    footerBar.hidden = true;
                    clearContainer(resultsBox);
                    setFeedback(feedbackBox, "", "");
                });
            }
        }

        function sendAnnotateRequest(forceConfirmed) {
            var confirmed = Boolean(forceConfirmed || confirmCheckbox.checked);
            var instruction = String(instrInput.value || "").trim();
            var fetchPromise;

            if (imageId) {
                fetchPromise = window.fetch(annotateUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRFToken": getCsrfToken(form),
                        "Accept": "application/json"
                    },
                    body: JSON.stringify({
                        image_id: imageId,
                        user_instruction: instruction,
                        confirm_restricted_outbound: confirmed,
                        allow_external_ai: true
                    })
                });
            } else {
                var fileInput = findImageFileField(form, fieldPrefix);
                var fileObj = fileInput && fileInput.files && fileInput.files[0];
                if (!fileObj) {
                    setFeedback(feedbackBox, "请先在下方文件控件中选择一张本地图片，再点击生成。", "warn");
                    return;
                }
                if (isRestrictedTarget && visionStatus.external_enabled && !confirmed) {
                    restrictedBox.hidden = false;
                    setFeedback(
                        feedbackBox,
                        "新上传图片默认按受限访问（restricted）处理，请先勾选“我已知晓，确认外发识别”或点击上方确认按钮后再外发识别。",
                        "warn"
                    );
                    return;
                }
                var fd = new window.FormData();
                fd.append("image_file", fileObj);
                fd.append("user_instruction", instruction);
                fd.append("confirm_restricted_outbound", confirmed ? "true" : "false");
                fd.append("allow_external_ai", "true");
                var colSelect = findImageCollectionField(form, fieldPrefix);
                if (colSelect && colSelect.value) {
                    fd.append("collection_id", String(colSelect.value));
                }
                fetchPromise = window.fetch(annotateUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "X-CSRFToken": getCsrfToken(form),
                        "Accept": "application/json"
                    },
                    body: fd
                });
            }

            generateBtn.disabled = true;
            confirmSendBtn.disabled = true;
            applyBtn.disabled = true;
            setFeedback(feedbackBox, "正在安全预处理图片并生成注释建议…", "ok");

            fetchPromise.then(function (resp) {
                return resp.json().then(function (data) {
                    return { status: resp.status, ok: resp.ok, data: data };
                });
            }).then(function (res) {
                if (res.status === 409 && res.data && res.data.code === "restricted_confirmation_required") {
                    restrictedBox.hidden = false;
                    confirmCheckbox.checked = false;
                    lastPromptMessage = res.data.message || "该图片为受限访问素材，需要你确认后再发送给外部视觉模型。";
                    setFeedback(feedbackBox, lastPromptMessage, "warn");
                    return;
                }
                if (!res.ok || !res.data || !res.data.ok) {
                    setFeedback(feedbackBox, (res.data && res.data.error) || "图片 AI 注释失败，请稍后重试。", "danger");
                    return;
                }
                setFeedback(feedbackBox, "", "");
                renderResults(res.data);
            }).catch(function () {
                setFeedback(feedbackBox, "请求图片 AI 注释接口失败，请检查网络连接与登录状态。", "danger");
            }).finally(function () {
                generateBtn.disabled = false;
                confirmSendBtn.disabled = false;
            });
        }

        generateBtn.addEventListener("click", function () {
            sendAnnotateRequest(false);
        });

        confirmSendBtn.addEventListener("click", function () {
            confirmCheckbox.checked = true;
            sendAnnotateRequest(true);
        });

        applyBtn.addEventListener("click", function () {
            if (!lastResponse || !lastResponse.suggestions) return;
            var suggestions = lastResponse.suggestions;
            var snapshotItems = [];
            var appliedCount = 0;

            [
                { key: "title", label: "标题" },
                { key: "description", label: "无障碍 Alt 描述" },
                { key: "caption", label: "图注" }
            ].forEach(function (spec) {
                var cb = resultsBox.querySelector('input[data-cai-img-adopt="' + spec.key + '"]');
                if (!cb || !cb.checked || cb.disabled) return;
                var el = findImageFormField(form, spec.key, fieldPrefix);
                if (!el) return;

                var nextVal = (spec.key === "description" && decorativeBlankAlt)
                    ? ""
                    : String(suggestions[spec.key] || "");
                var beforeVal = String(el.value !== undefined && el.value !== null ? el.value : "");
                el.value = nextVal;
                el.dispatchEvent(new Event("input", { bubbles: true }));
                el.dispatchEvent(new Event("change", { bubbles: true }));
                snapshotItems.push({
                    kind: "input",
                    key: spec.key,
                    label: spec.label,
                    el: el,
                    before: beforeVal,
                    applied: String(el.value !== undefined && el.value !== null ? el.value : "")
                });
                appliedCount += 1;
            });

            var tagsAdoptCb = resultsBox.querySelector('input[data-cai-img-adopt="tags"]');
            if (tagsAdoptCb && tagsAdoptCb.checked && !tagsAdoptCb.disabled) {
                var tagEl = findImageFormField(form, "tags", fieldPrefix);
                var tagsCardEl = resultsBox.querySelector('[data-cai-img-field-card="tags"]');
                if (tagEl && tagsCardEl) {
                    var selectedTags = [];
                    tagsCardEl.querySelectorAll('input[data-cai-img-tag-item]:checked').forEach(function (cb) {
                        if (cb.value) selectedTags.push(cb.value);
                    });
                    var beforeTags = readTagsFromInput(tagEl);
                    var beforeRawTags = String(tagEl.value !== undefined && tagEl.value !== null ? tagEl.value : "");
                    writeTagsToInput(tagEl, selectedTags);
                    var appliedTags = readTagsFromInput(tagEl);
                    snapshotItems.push({
                        kind: "tags",
                        key: "tags",
                        label: "图片标签",
                        el: tagEl,
                        before: beforeTags,
                        beforeRawValue: beforeRawTags,
                        applied: appliedTags
                    });
                    appliedCount += 1;
                }
            }

            if (appliedCount > 0) {
                lastSnapshot = snapshotItems;
                undoBtn.disabled = false;
                setFeedback(
                    feedbackBox,
                    "已将 " + appliedCount + " 项注释回填到当前表单（尚未保存，请核对后手动点击保存）。",
                    "ok"
                );
            } else {
                setFeedback(feedbackBox, "未勾选任何可回填的图片字段。", "warn");
            }
        });

        undoBtn.addEventListener("click", function () {
            if (!Array.isArray(lastSnapshot) || lastSnapshot.length === 0) return;
            var skipped = [];
            var restored = 0;
            lastSnapshot.forEach(function (item) {
                if (!item.el) return;
                if (item.kind === "tags") {
                    var curTags = readTagsFromInput(item.el);
                    if (!areStringArraysEqual(curTags, item.applied)) {
                        skipped.push(item.label);
                        return;
                    }
                    if (item.before && item.before.length > 0) {
                        writeTagsToInput(item.el, item.before);
                    } else {
                        writeTagsToInput(item.el, []);
                        item.el.value = item.beforeRawValue || "";
                        item.el.dispatchEvent(new Event("input", { bubbles: true }));
                        item.el.dispatchEvent(new Event("change", { bubbles: true }));
                    }
                    restored += 1;
                    return;
                }
                var cur = String(item.el.value !== undefined && item.el.value !== null ? item.el.value : "");
                if (cur !== item.applied) {
                    skipped.push(item.label);
                    return;
                }
                item.el.value = item.before;
                item.el.dispatchEvent(new Event("input", { bubbles: true }));
                item.el.dispatchEvent(new Event("change", { bubbles: true }));
                restored += 1;
            });
            lastSnapshot = null;
            undoBtn.disabled = true;
            if (skipped.length > 0) {
                var prefixMsg = restored > 0 ? "已还原未修改字段；" : "";
                setFeedback(
                    feedbackBox,
                    prefixMsg + "已跳过你在回填后手动修改过的字段：" + skipped.join("、") + "，保留你的最新内容。",
                    "warn"
                );
            } else if (restored > 0) {
                setFeedback(feedbackBox, "已撤销本次 AI 回填，恢复表单原始内容。", "ok");
            }
        });

        var titleInput = findImageFormField(form, "title", fieldPrefix);
        insertCardAtFormTop(form, card, titleInput);
        return card;
    }

    function setupMultipleUploadObserver(visionStatus) {
        var uploadList = document.getElementById("upload-list");
        if (!uploadList) return;

        function attachToItemForms() {
            uploadList.querySelectorAll("form").forEach(function (itemForm) {
                var mounted = itemForm.getAttribute("data-cai-image-mounted");
                if (mounted === "1" || mounted === "true") return;
                var action = String(itemForm.getAttribute("action") || "");
                var m = action.match(/\/multiple\/(\d+)\/?/);
                if (!m) return;
                var imgId = parseInt(m[1], 10);
                if (!imgId) return;
                var titleInput = itemForm.querySelector('[name$="-title"]');
                var prefix = "";
                if (titleInput && titleInput.name && titleInput.name.endsWith("-title")) {
                    prefix = titleInput.name.slice(0, -"-title".length);
                }
                buildImageAssistantCard({
                    form: itemForm,
                    mode: "multiple",
                    imageId: imgId,
                    fieldPrefix: prefix,
                    visionStatus: visionStatus,
                    imageVisibility: "restricted"
                });
            });
        }

        var observer = new window.MutationObserver(attachToItemForms);
        observer.observe(uploadList, { childList: true, subtree: true });
        attachToItemForms();
    }

    function isChooserUploadForm(form) {
        if (!form || form.tagName !== "FORM") return false;
        var mounted = form.getAttribute("data-cai-image-mounted");
        if (mounted === "1" || mounted === "true") return false;
        var action = String(form.getAttribute("action") || "");
        if (action.indexOf("/images/chooser/") === -1) return false;
        if (form.hasAttribute("data-chooser-modal-creation-form")) {
            return true;
        }
        return Boolean(form.querySelector('input[type="file"][name*="file"]'));
    }

    function mountChooserModalForm(form, visionStatus) {
        if (!isChooserUploadForm(form)) return;
        var prefix = detectFormFieldPrefix(form);
        buildImageAssistantCard({
            form: form,
            mode: "chooser",
            imageId: null,
            fieldPrefix: prefix,
            visionStatus: visionStatus,
            imageVisibility: "restricted"
        });
    }

    function setupChooserModalObserver(visionStatus) {
        if (!document.body) return;
        document.querySelectorAll('form[action*="/images/chooser/"]').forEach(function (form) {
            mountChooserModalForm(form, visionStatus);
        });
        if (chooserObserverStarted || typeof window.MutationObserver !== "function") return;
        chooserObserverStarted = true;

        var observer = new window.MutationObserver(function (mutations) {
            mutations.forEach(function (mutation) {
                mutation.addedNodes.forEach(function (node) {
                    if (!node || node.nodeType !== 1) return;
                    if (node.tagName === "FORM") {
                        mountChooserModalForm(node, visionStatus);
                        return;
                    }
                    if (typeof node.querySelectorAll === "function") {
                        node.querySelectorAll('form[action*="/images/chooser/"]').forEach(function (form) {
                            mountChooserModalForm(form, visionStatus);
                        });
                    }
                });
            });
        });
        observer.observe(document.body, { childList: true, subtree: true });
    }

    function fetchImageAiStatus(statusUrl, imageId) {
        if (!imageId && defaultStatusPromise) {
            return defaultStatusPromise;
        }
        var url = statusUrl;
        if (imageId) {
            url += (url.indexOf("?") === -1 ? "?" : "&") + "image_id=" + encodeURIComponent(String(imageId));
        }
        var reqPromise = window.fetch(url, {
            method: "GET",
            credentials: "same-origin",
            headers: { "Accept": "application/json" }
        }).then(function (resp) {
            if (!resp.ok) return null;
            return resp.json();
        }).catch(function () {
            return null;
        });
        if (!imageId) {
            defaultStatusPromise = reqPromise;
        }
        return reqPromise;
    }

    function bootstrapImageAssistant() {
        var route = parseImageRoute(window.location.pathname);
        var cfg = getConfig();
        if (!cfg.statusUrl || !cfg.annotateUrl || typeof window.fetch !== "function") return;

        var targetImageId = (route && route.mode === "edit" && route.imageId) ? route.imageId : null;
        fetchImageAiStatus(cfg.statusUrl, targetImageId).then(function (data) {
            if (!data || data.supported !== true) return;
            var visionStatus = data.vision_status || {};

            // 所有后台页面（含文章/指南/项目编辑页等）只要 supported===true 即监听 Image Chooser 弹窗
            setupChooserModalObserver(visionStatus);

            if (!route) return;
            if (route.mode === "multiple") {
                setupMultipleUploadObserver(visionStatus);
                return;
            }
            var form = document.getElementById("w-editor-form") ||
                document.querySelector("form[data-edit-form]") ||
                document.querySelector("main form");
            if (!form) return;
            buildImageAssistantCard({
                form: form,
                mode: route.mode,
                imageId: route.imageId || null,
                fieldPrefix: detectFormFieldPrefix(form),
                visionStatus: visionStatus,
                imageVisibility: data.image_visibility || ""
            });
        }).catch(function () {
            // 探测失败静默忽略，不影响原生图片管理页操作
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bootstrapImageAssistant);
    } else {
        bootstrapImageAssistant();
    }
})(window, document);

