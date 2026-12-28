/**
 * Wagtail 8.1 页面编辑器：标签建议与相关文章候选面板 (admin-content-suggestions.js)
 *
 * 严格安全与交互约束：
 * 1. 纯 DOM API + textContent 安全渲染，严禁 innerHTML 拼接任何接口文本；
 * 2. 相关文章链接仅放行本站相对路径（/ 开头且排除 //、\、控制字符与路径穿越）；
 * 3. 安全快照白名单提取：仅采样标题、摘要与纯文本语义块，明确排除 interactive_html、
 *    code、table、image、embed、answer、raw_html、文件 input、隐藏凭据与 Cookie；
 * 4. 严格有界：最多 64 段、单段最多 4000 字符、总计最多 32000 字符；正式标签不截断；
 * 5. 陈旧响应拦截：结合 requestSeq、session_nonce 与本地快照签名拦截并发旧响应及
 *    请求期间表单变更，禁用旧指纹采纳并提示重新刷新；
 * 6. 忽略与撤销状态仅存 JS 内存 Set/Map，绝不写入浏览器持久存储，绝不自动保存/发布。
 */
(function (globalRoot) {
    "use strict";

    var MAX_SEGMENTS = 64;
    var MAX_SEGMENT_CHARS = 4000;
    var MAX_TOTAL_CHARS = 32000;
    var MAX_TITLE_CHARS = 500;
    var MAX_SUMMARY_CHARS = 2000;

    var UPLOAD_TOKEN_RE = /<!--cb-vditor-upload:[A-Za-z0-9]+-->/g;
    var CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;

    var ALLOWED_BLOCK_TYPES = Object.freeze({
        paragraph: true,
        markdown: true,
        markdown_block: true,
        md: true,
        rich_text: true,
        richtext: true,
        heading: true,
        section_heading: true,
        list: true,
        bullet_list: true,
        numbered_list: true,
        checklist: true,
        callout: true,
        note: true,
        tip: true,
        quote: true,
        blockquote: true,
        intro: true,
        summary: true,
        lead: true,
        overview: true,
        text: true
    });

    var EXCLUDED_BLOCK_TYPES = Object.freeze({
        interactive_html: true,
        html: true,
        raw_html: true,
        html_source: true,
        html_document: true,
        code: true,
        code_block: true,
        codeblock: true,
        table: true,
        data_table: true,
        image: true,
        image_block: true,
        gallery: true,
        figure: true,
        media: true,
        media_text: true,
        embed: true,
        video: true,
        audio: true,
        document: true,
        file: true,
        answer: true,
        qa_answer: true,
        solution: true,
        quiz_answer: true
    });

    var EXCLUDED_SUBFIELD_KEYS = Object.freeze({
        html_source: true,
        raw_html: true,
        html_document: true,
        html: true,
        code: true,
        code_block: true,
        source_code: true,
        answer: true,
        qa_answer: true,
        solution: true,
        image: true,
        image_id: true,
        file: true,
        document: true,
        embed: true,
        table: true,
        rows: true,
        headers: true,
        password: true,
        passwd: true,
        token: true,
        secret: true,
        api_key: true,
        apikey: true,
        csrfmiddlewaretoken: true,
        cookie: true
    });

    var ALLOWED_SUBFIELD_KEYS = Object.freeze({
        text: true,
        content: true,
        body: true,
        markdown: true,
        heading: true,
        title: true,
        summary: true,
        intro: true,
        paragraph: true,
        description: true,
        label: true,
        quote: true,
        attribution: true,
        items: true,
        value: true
    });

    var DRAFTAIL_CAPABLE_BLOCKS = Object.freeze({
        rich_text: true,
        richtext: true,
        paragraph: true,
        intro: true,
        summary: true,
        callout: true,
        quote: true,
        blockquote: true
    });

    var TYPE_KEY_LABELS = Object.freeze({
        blog: "博客",
        blog_page: "博客",
        guide: "指南",
        guide_page: "指南",
        project: "项目",
        project_page: "项目",
        note: "笔记",
        note_page: "笔记"
    });

    function normalizeTagKey(tagOrName) {
        if (tagOrName && typeof tagOrName === "object") {
            return String(tagOrName.name || "").trim().toLowerCase();
        }
        return String(tagOrName || "").trim().toLowerCase();
    }

    function getRelatedKey(item) {
        if (!item || typeof item !== "object") return "";
        if (item.page_id !== undefined && item.page_id !== null && item.page_id !== "") {
            return "page:" + String(item.page_id);
        }
        if (item.url) return "url:" + String(item.url);
        return "title:" + String(item.title || "");
    }

    function generateSessionNonce(win) {
        var w = win || globalRoot;
        if (w && w.crypto) {
            if (typeof w.crypto.randomUUID === "function") {
                return w.crypto.randomUUID();
            }
            if (typeof w.crypto.getRandomValues === "function") {
                var bytes = new Uint8Array(16);
                w.crypto.getRandomValues(bytes);
                var hex = [];
                for (var i = 0; i < bytes.length; i += 1) {
                    hex.push(bytes[i].toString(16).padStart(2, "0"));
                }
                return hex.join("");
            }
        }
        return "cs-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
    }

    /**
     * 解析 Wagtail 页面编辑/新建路由上下文。
     * 非页面编辑或新建路径返回 null，静默跳过面板挂载。
     */
    function parseEditorContext(pathname) {
        if (typeof pathname !== "string" || !pathname) return null;
        var cleanPath = pathname.split("?")[0].split("#")[0];
        var editMatch = cleanPath.match(/(?:^|\/)pages\/(\d+)\/edit\/?$/);
        if (editMatch) {
            var pageId = parseInt(editMatch[1], 10);
            if (!isFinite(pageId) || pageId <= 0) return null;
            return {
                mode: "edit",
                pageId: pageId,
                parentId: null,
                appLabel: null,
                model: null
            };
        }
        var addMatch = cleanPath.match(/(?:^|\/)pages\/add\/([a-zA-Z0-9_]+)\/([a-zA-Z0-9_]+)\/(\d+)\/?$/);
        if (addMatch) {
            var parentId = parseInt(addMatch[3], 10);
            if (!isFinite(parentId) || parentId <= 0) return null;
            return {
                mode: "create",
                pageId: null,
                parentId: parentId,
                appLabel: addMatch[1],
                model: addMatch[2]
            };
        }
        return null;
    }

    /**
     * 仅放行 / 开头的本站相对路径；严格拒绝协议相对、外部 URL、反斜杠、
     * 控制字符、非法编码与路径穿越段 (..)。
     */
    function isSafeRelativeUrl(url) {
        if (typeof url !== "string" || !url) return false;
        if (url !== url.trim()) return false;
        if (CONTROL_CHAR_RE.test(url)) return false;
        if (url.charAt(0) !== "/") return false;
        if (url.length >= 2 && url.charAt(1) === "/") return false;
        if (url.indexOf("\\") !== -1) return false;

        var pathOnly = url.split("?")[0].split("#")[0];
        var segments = pathOnly.split("/");
        for (var i = 0; i < segments.length; i += 1) {
            var rawSeg = segments[i];
            if (rawSeg === "..") return false;
            if (!rawSeg) continue;
            var decoded = "";
            try {
                decoded = decodeURIComponent(rawSeg);
            } catch (_e) {
                return false;
            }
            if (
                decoded === ".." ||
                decoded.indexOf("/") !== -1 ||
                decoded.indexOf("\\") !== -1 ||
                CONTROL_CHAR_RE.test(decoded)
            ) {
                return false;
            }
        }
        return true;
    }

    function isDraftailJsonString(rawValue) {
        if (typeof rawValue !== "string") return false;
        var trimmed = rawValue.trim();
        if (!trimmed || trimmed.charAt(0) !== "{") return false;
        try {
            var parsed = JSON.parse(trimmed);
            return Boolean(parsed && Array.isArray(parsed.blocks));
        } catch (_e) {
            return false;
        }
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
                    for (var i = 0; i < parsed.blocks.length; i += 1) {
                        var blk = parsed.blocks[i];
                        if (!blk) continue;
                        var txt = String(blk.text || "").trim();
                        if (!txt) continue;
                        lines.push(txt);
                    }
                    return lines.join("\n");
                }
            } catch (_e) {
                // 非 JSON 时按普通文本处理
            }
        }
        return trimmed;
    }

    function sanitizePlainText(rawText) {
        if (rawText === null || rawText === undefined) return "";
        return String(rawText)
            .replace(UPLOAD_TOKEN_RE, "")
            .replace(/\r\n?/g, "\n")
            .trim();
    }

    function isExcludedKeyName(keyName) {
        var low = String(keyName || "").trim().toLowerCase();
        if (!low) return true;
        if (EXCLUDED_SUBFIELD_KEYS[low]) return true;
        var parts = low.split(/[-_./]+/);
        for (var i = 0; i < parts.length; i += 1) {
            if (EXCLUDED_SUBFIELD_KEYS[parts[i]]) return true;
        }
        return false;
    }

    function isAllowedBlockType(blockType) {
        var low = String(blockType || "").trim().toLowerCase();
        if (!low) return false;
        if (EXCLUDED_BLOCK_TYPES[low]) return false;
        return Boolean(ALLOWED_BLOCK_TYPES[low]);
    }

    function isSafeReadableInput(el, allowDraftailHidden) {
        if (!el) return false;
        var inputType = String(
            el.type || (typeof el.getAttribute === "function" ? el.getAttribute("type") : "") || ""
        ).toLowerCase();
        if (inputType === "file" || inputType === "password") return false;

        var fieldName = String(
            el.name || (typeof el.getAttribute === "function" ? el.getAttribute("name") : "") || ""
        );
        if (fieldName && isExcludedKeyName(fieldName)) return false;

        if (inputType === "hidden") {
            if (!allowDraftailHidden) return false;
            var hasDraftailAttr =
                typeof el.getAttribute === "function" &&
                el.getAttribute("data-draftail-input") !== null;
            if (!hasDraftailAttr && !isDraftailJsonString(String(el.value || ""))) {
                return false;
            }
        }
        return true;
    }

    function extractTextFromStructuredValue(blockType, rawValue, depth) {
        if (depth > 4 || rawValue === null || rawValue === undefined) return "";
        if (typeof rawValue === "string") {
            var text = DRAFTAIL_CAPABLE_BLOCKS[blockType] ? draftailJsonToText(rawValue) : rawValue;
            return sanitizePlainText(text);
        }
        if (Array.isArray(rawValue)) {
            var listParts = [];
            for (var i = 0; i < rawValue.length; i += 1) {
                var itemText = extractTextFromStructuredValue(blockType, rawValue[i], depth + 1);
                if (itemText) listParts.push(itemText);
            }
            return listParts.join("\n");
        }
        if (typeof rawValue === "object") {
            var objParts = [];
            var keys = Object.keys(rawValue);
            for (var k = 0; k < keys.length; k += 1) {
                var key = keys[k];
                var lowKey = String(key || "").trim().toLowerCase();
                if (isExcludedKeyName(lowKey)) continue;
                if (!ALLOWED_SUBFIELD_KEYS[lowKey]) continue;
                var subText = extractTextFromStructuredValue(blockType, rawValue[key], depth + 1);
                if (subText) objParts.push(subText);
            }
            return objParts.join("\n");
        }
        return "";
    }

    function readTagsFromInput(el, win) {
        if (!el) return [];
        var w = win || globalRoot;
        if (w && w.jQuery && w.jQuery.fn && typeof w.jQuery.fn.tagit === "function") {
            var $el = w.jQuery(el);
            if ($el && ($el.data("ui-tagit") || $el.data("uiTagit"))) {
                try {
                    var assigned = $el.tagit("assignedTags");
                    if (Array.isArray(assigned)) {
                        return assigned
                            .map(function (t) { return String(t || "").trim(); })
                            .filter(Boolean);
                    }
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

    /**
     * 合并已有标签与待追加建议标签：
     * - 按 casefold (toLowerCase) 去重；
     * - 绝不覆盖、不删减、不截断用户已有正式标签（即使 >= 6 个）。
     */
    function mergeTagValue(existingTags, tagsToAdd) {
        var existingList = Array.isArray(existingTags)
            ? existingTags
            : String(existingTags || "").split(",");
        var addList = Array.isArray(tagsToAdd)
            ? tagsToAdd
            : (tagsToAdd ? [tagsToAdd] : []);

        var seen = new Set();
        var merged = [];
        var added = [];

        for (var i = 0; i < existingList.length; i += 1) {
            var rawExisting = existingList[i];
            var cleanExisting = String(
                rawExisting && typeof rawExisting === "object" ? rawExisting.name : (rawExisting || "")
            ).trim();
            if (!cleanExisting) continue;
            var existingKey = cleanExisting.toLowerCase();
            if (!seen.has(existingKey)) {
                seen.add(existingKey);
                merged.push(cleanExisting);
            }
        }

        for (var j = 0; j < addList.length; j += 1) {
            var rawNext = addList[j];
            var cleanNext = String(
                rawNext && typeof rawNext === "object" ? rawNext.name : (rawNext || "")
            ).trim();
            if (!cleanNext) continue;
            var nextKey = cleanNext.toLowerCase();
            if (!seen.has(nextKey)) {
                seen.add(nextKey);
                merged.push(cleanNext);
                added.push(cleanNext);
            }
        }

        return {
            tags: merged,
            added: added,
            value: merged.join(", ")
        };
    }

    function dispatchFormEvents(el, win) {
        if (!el || typeof el.dispatchEvent !== "function") return;
        var w = win || globalRoot;
        var EventCtor = w && typeof w.Event === "function" ? w.Event : null;
        var names = ["input", "change"];
        for (var i = 0; i < names.length; i += 1) {
            var evt = EventCtor ? new EventCtor(names[i], { bubbles: true }) : { type: names[i], bubbles: true };
            el.dispatchEvent(evt);
        }
    }

    /**
     * 安全追加标签到 Wagtail #id_tags / tagit 输入框，绝不覆盖已有标签，绝不触发自动保存。
     */
    function applyTagsToInput(el, tagsToAdd, win) {
        var existing = readTagsFromInput(el, win);
        var merged = mergeTagValue(existing, tagsToAdd);
        if (!el || merged.added.length === 0) {
            return merged;
        }
        var w = win || globalRoot;
        if (w && w.jQuery && w.jQuery.fn && typeof w.jQuery.fn.tagit === "function") {
            var $el = w.jQuery(el);
            if ($el && ($el.data("ui-tagit") || $el.data("uiTagit"))) {
                try {
                    for (var i = 0; i < merged.added.length; i += 1) {
                        $el.tagit("createTag", merged.added[i]);
                    }
                    dispatchFormEvents(el, w);
                    return merged;
                } catch (_e) {
                    // 回退至原生 input 写入
                }
            }
        }
        el.value = merged.value;
        dispatchFormEvents(el, w);
        return merged;
    }

    function findEditForm(doc) {
        if (!doc) return null;
        if (typeof doc.getElementById === "function") {
            var byId = doc.getElementById("page-edit-form");
            if (byId) return byId;
        }
        if (typeof doc.querySelector === "function") {
            return doc.querySelector("form[data-edit-form]");
        }
        return null;
    }

    function queryInScope(scope, doc, selector) {
        if (scope && typeof scope.querySelector === "function") {
            var found = scope.querySelector(selector);
            if (found) return found;
        }
        if (doc && typeof doc.querySelector === "function") {
            return doc.querySelector(selector);
        }
        return null;
    }

    function queryAllInScope(scope, doc, selector) {
        var target = (scope && typeof scope.querySelectorAll === "function") ? scope : doc;
        if (!target || typeof target.querySelectorAll !== "function") return [];
        var nodes = target.querySelectorAll(selector);
        return nodes ? Array.prototype.slice.call(nodes) : [];
    }

    function discoverStreamFieldNames(scope, doc) {
        var seen = new Set();
        var names = [];
        function addName(raw) {
            var clean = String(raw || "").trim();
            if (!clean || seen.has(clean)) return;
            var low = clean.toLowerCase();
            if (isExcludedKeyName(low) || EXCLUDED_BLOCK_TYPES[low]) return;
            if (low.indexOf("related") !== -1 || low.indexOf("gallery") !== -1 || low.indexOf("attachment") !== -1) {
                return;
            }
            seen.add(clean);
            names.push(clean);
        }
        addName("body");
        var countInputs = queryAllInScope(scope, doc, 'input[name$="-count"]');
        for (var i = 0; i < countInputs.length; i += 1) {
            var inp = countInputs[i];
            var n = String((inp && inp.name) || (inp && typeof inp.getAttribute === "function" && inp.getAttribute("name")) || "");
            if (n.length > 6 && n.slice(-6) === "-count") {
                addName(n.slice(0, -6));
            }
        }
        return names;
    }

    function collectStreamSegmentsFromRootBlock(fieldName, rootBlock) {
        var rawItems = rootBlock.getValue() || [];
        var out = [];
        for (var i = 0; i < rawItems.length; i += 1) {
            var item = rawItems[i];
            if (!item || !item.type) continue;
            var btype = String(item.type).trim().toLowerCase();
            if (!isAllowedBlockType(btype)) continue;
            var text = extractTextFromStructuredValue(btype, item.value, 0);
            if (text) {
                out.push({
                    field_name: fieldName,
                    block_type: btype,
                    text: text
                });
            }
        }
        return out;
    }

    function collectStreamSegmentsFromDom(fieldName, scope, doc) {
        var countInput = queryInScope(scope, doc, 'input[name="' + fieldName + '-count"]');
        var count = countInput ? parseInt(countInput.value || "0", 10) : 0;
        if (!isFinite(count) || count <= 0) return [];

        var orderedItems = [];
        for (var i = 0; i < count; i += 1) {
            var prefix = fieldName + "-" + i;
            var deletedEl = queryInScope(scope, doc, 'input[name="' + prefix + '-deleted"]');
            if (deletedEl && (deletedEl.value === "1" || deletedEl.value === "true")) continue;

            var typeEl = queryInScope(scope, doc, 'input[name="' + prefix + '-type"]');
            if (!typeEl || !typeEl.value) continue;
            var btype = String(typeEl.value).trim().toLowerCase();
            if (!isAllowedBlockType(btype)) continue;

            var orderEl = queryInScope(scope, doc, 'input[name="' + prefix + '-order"]');
            var orderVal = orderEl ? parseInt(orderEl.value, 10) : i;
            if (!isFinite(orderVal)) orderVal = i;

            var text = "";
            var singleValEl = queryInScope(scope, doc, '[name="' + prefix + '-value"]');
            if (singleValEl) {
                if (isSafeReadableInput(singleValEl, Boolean(DRAFTAIL_CAPABLE_BLOCKS[btype]))) {
                    text = extractTextFromStructuredValue(btype, singleValEl.value, 0);
                }
            } else {
                var subPrefix = prefix + "-value-";
                var subInputs = queryAllInScope(scope, doc, '[name^="' + subPrefix + '"]');
                var parts = [];
                for (var j = 0; j < subInputs.length; j += 1) {
                    var subEl = subInputs[j];
                    if (!subEl) continue;
                    var subName = String(subEl.name || (typeof subEl.getAttribute === "function" ? subEl.getAttribute("name") : "") || "");
                    if (subName.indexOf(subPrefix) !== 0) continue;
                    var subKey = subName.slice(subPrefix.length);
                    var keySegments = subKey.split("-").filter(Boolean);
                    var hasExcluded = false;
                    for (var s = 0; s < keySegments.length; s += 1) {
                        if (isExcludedKeyName(keySegments[s])) {
                            hasExcluded = true;
                            break;
                        }
                    }
                    if (hasExcluded) continue;
                    var leafKey = keySegments[keySegments.length - 1] || "";
                    var firstKey = keySegments[0] || "";
                    if (!ALLOWED_SUBFIELD_KEYS[leafKey.toLowerCase()] && !ALLOWED_SUBFIELD_KEYS[firstKey.toLowerCase()]) {
                        continue;
                    }
                    if (!isSafeReadableInput(subEl, Boolean(DRAFTAIL_CAPABLE_BLOCKS[btype]))) continue;
                    var subText = extractTextFromStructuredValue(btype, subEl.value, 0);
                    if (subText) parts.push(subText);
                }
                text = parts.join("\n");
            }

            if (text) {
                orderedItems.push({
                    order: orderVal,
                    index: i,
                    field_name: fieldName,
                    block_type: btype,
                    text: text
                });
            }
        }

        orderedItems.sort(function (a, b) {
            if (a.order !== b.order) return a.order - b.order;
            return a.index - b.index;
        });

        return orderedItems.map(function (it) {
            return {
                field_name: it.field_name,
                block_type: it.block_type,
                text: it.text
            };
        });
    }

    /**
     * 从当前编辑页面 DOM 安全提取纯文本快照，用于提交后端预览建议。
     * 严禁读取 Cookie、文件 input、密码/隐藏凭据、interactive_html、code、table、image、embed、answer。
     */
    function extractSnapshotFromDocument(doc, win) {
        var empty = {
            title: "",
            summary: "",
            text_segments: [],
            selected_tags: []
        };
        if (!doc) return empty;

        var form = findEditForm(doc);

        // 1. 标题
        var title = "";
        var titleEl = queryInScope(form, doc, '#id_title, [name="title"]');
        if (titleEl && isSafeReadableInput(titleEl, false)) {
            title = sanitizePlainText(titleEl.value).slice(0, MAX_TITLE_CHARS);
        }

        // 2. 摘要（优先 summary，回退 intro）
        var summary = "";
        var summaryEl = queryInScope(form, doc, '#id_summary, [name="summary"]');
        if (summaryEl && isSafeReadableInput(summaryEl, true)) {
            summary = sanitizePlainText(draftailJsonToText(summaryEl.value)).slice(0, MAX_SUMMARY_CHARS);
        }
        if (!summary) {
            var introEl = queryInScope(form, doc, '#id_intro, [name="intro"]');
            if (introEl && isSafeReadableInput(introEl, true)) {
                summary = sanitizePlainText(draftailJsonToText(introEl.value)).slice(0, MAX_SUMMARY_CHARS);
            }
        }

        // 3. 当前已选正式标签（完整保留，绝不截断）
        var tagEl = queryInScope(form, doc, '#id_tags, [name="tags"]');
        var mergedTags = mergeTagValue(readTagsFromInput(tagEl, win), []).tags;
        var selectedTags = mergedTags.map(function (name) {
            return { name: name };
        });

        // 4. StreamField 纯文本语义段（严格白名单 + 边界裁剪）
        var rawSegments = [];
        var streamFieldNames = discoverStreamFieldNames(form, doc);
        var hasBodyStream = false;
        for (var i = 0; i < streamFieldNames.length; i += 1) {
            var fname = streamFieldNames[i];
            var rootEl = typeof doc.getElementById === "function" ? doc.getElementById(fname + "-root") : null;
            var hasCountEl = Boolean(queryInScope(form, doc, 'input[name="' + fname + '-count"]'));
            if (fname === "body" && (rootEl || hasCountEl)) {
                hasBodyStream = true;
            }
            if (rootEl && rootEl.rootBlock && typeof rootEl.rootBlock.getValue === "function") {
                rawSegments = rawSegments.concat(collectStreamSegmentsFromRootBlock(fname, rootEl.rootBlock));
            } else if (hasCountEl) {
                rawSegments = rawSegments.concat(collectStreamSegmentsFromDom(fname, form, doc));
            }
        }

        // 兼容非 StreamField 的纯文本 body 字段
        if (!hasBodyStream && rawSegments.length === 0) {
            var plainBody = queryInScope(form, doc, 'textarea[name="body"], #id_body');
            if (plainBody && isSafeReadableInput(plainBody, true)) {
                var plainBodyText = sanitizePlainText(draftailJsonToText(plainBody.value));
                if (plainBodyText) {
                    rawSegments.push({
                        field_name: "body",
                        block_type: "paragraph",
                        text: plainBodyText
                    });
                }
            }
        }

        var boundedSegments = [];
        var totalChars = 0;
        for (var s = 0; s < rawSegments.length; s += 1) {
            if (boundedSegments.length >= MAX_SEGMENTS || totalChars >= MAX_TOTAL_CHARS) {
                break;
            }
            var seg = rawSegments[s];
            var cleanText = sanitizePlainText(seg.text);
            if (!cleanText) continue;
            var remaining = MAX_TOTAL_CHARS - totalChars;
            var maxAllowed = remaining < MAX_SEGMENT_CHARS ? remaining : MAX_SEGMENT_CHARS;
            if (maxAllowed <= 0) break;
            var sliced = cleanText.length > maxAllowed ? cleanText.slice(0, maxAllowed) : cleanText;
            if (!sliced) continue;
            boundedSegments.push({
                field_name: seg.field_name,
                block_type: seg.block_type,
                text: sliced,
                char_offset: totalChars
            });
            totalChars += sliced.length;
        }

        return {
            title: title,
            summary: summary,
            text_segments: boundedSegments,
            selected_tags: selectedTags
        };
    }

    /**
     * 生成确定性本地快照签名，用于精确检测表单在请求期间或结果展示后是否发生变化。
     */
    function computeSnapshotSignature(snapshot) {
        if (!snapshot || typeof snapshot !== "object") return "";
        var normalized = {
            title: String(snapshot.title || ""),
            summary: String(snapshot.summary || ""),
            text_segments: Array.isArray(snapshot.text_segments)
                ? snapshot.text_segments.map(function (seg) {
                    return {
                        field_name: String((seg && seg.field_name) || ""),
                        block_type: String((seg && seg.block_type) || ""),
                        text: String((seg && seg.text) || ""),
                        char_offset: Number((seg && seg.char_offset) || 0)
                    };
                })
                : [],
            selected_tags: Array.isArray(snapshot.selected_tags)
                ? snapshot.selected_tags.map(function (t) {
                    return String((t && t.name) || "").trim().toLowerCase();
                })
                : []
        };
        return JSON.stringify(normalized);
    }

    /**
     * 纯内存会话状态管理器（仅使用 Set/Map，严禁写入任何持久化存储）。
     */
    function createSuggestionStore(options) {
        var opts = options && typeof options === "object" ? options : {};
        var ignoredTags = new Set();
        var ignoredRelated = new Set();

        var state = {
            sessionNonce: String(opts.sessionNonce || generateSessionNonce(opts.window)),
            requestSeq: 0,
            inFlightSignature: "",
            activeSignature: "",
            activeFingerprint: "",
            loading: false,
            stale: false,
            staleReason: "",
            lastError: "",
            lastResponse: null
        };

        function getState() {
            return {
                sessionNonce: state.sessionNonce,
                requestSeq: state.requestSeq,
                inFlightSignature: state.inFlightSignature,
                activeSignature: state.activeSignature,
                activeFingerprint: state.activeFingerprint,
                loading: state.loading,
                stale: state.stale,
                staleReason: state.staleReason,
                lastError: state.lastError,
                lastResponse: state.lastResponse
            };
        }

        function beginRequest(sentSignature) {
            state.requestSeq += 1;
            state.inFlightSignature = String(sentSignature || "");
            state.loading = true;
            state.lastError = "";
            return {
                requestSeq: state.requestSeq,
                sessionNonce: state.sessionNonce
            };
        }

        function failRequest(reqSeq, errorMessage) {
            if (reqSeq !== state.requestSeq) {
                return { accepted: false, reason: "superseded" };
            }
            state.loading = false;
            state.lastError = String(errorMessage || "获取建议失败，请稍后重试。");
            return { accepted: true };
        }

        function commitResponse(reqSeq, responseData, liveSignature) {
            if (reqSeq !== state.requestSeq) {
                return { accepted: false, reason: "superseded" };
            }
            if (!responseData || typeof responseData !== "object") {
                state.loading = false;
                state.lastError = "建议响应格式异常，请稍后重试。";
                return { accepted: false, reason: "invalid_payload" };
            }
            // 当会话已持有 sessionNonce 时，响应必须严格回显相同 nonce（禁止放行缺失或空串）
            if (
                state.sessionNonce &&
                (typeof responseData.session_nonce !== "string" ||
                    responseData.session_nonce !== state.sessionNonce)
            ) {
                state.loading = false;
                return { accepted: false, reason: "nonce_mismatch" };
            }

            state.loading = false;
            state.lastError = "";
            state.lastResponse = responseData;
            state.activeSignature = state.inFlightSignature;
            state.activeFingerprint = String(responseData.snapshot_fingerprint || "");

            var mutatedDuringRequest = Boolean(
                liveSignature &&
                state.inFlightSignature &&
                liveSignature !== state.inFlightSignature
            );
            state.stale = mutatedDuringRequest;
            state.staleReason = mutatedDuringRequest
                ? "表单已更新，请重新刷新建议。"
                : "";

            return {
                accepted: true,
                stale: state.stale
            };
        }

        function markStale(reason) {
            if (!state.lastResponse) return false;
            state.stale = true;
            state.staleReason = String(reason || "表单已更新，请重新刷新建议。");
            return true;
        }

        function syncActiveSignature(newSignature) {
            if (state.lastResponse && !state.stale) {
                state.activeSignature = String(newSignature || "");
            }
        }

        function ignoreTag(tagOrName) {
            var key = normalizeTagKey(tagOrName);
            if (!key) return false;
            ignoredTags.add(key);
            return true;
        }

        function undoIgnoreTag(tagOrName) {
            var key = normalizeTagKey(tagOrName);
            if (!key) return false;
            return ignoredTags.delete(key);
        }

        function isTagIgnored(tagOrName) {
            var key = normalizeTagKey(tagOrName);
            return Boolean(key && ignoredTags.has(key));
        }

        function undoAllIgnoredTags() {
            var count = ignoredTags.size;
            ignoredTags.clear();
            return count;
        }

        function getIgnoredTagCount() {
            return ignoredTags.size;
        }

        function ignoreRelated(itemOrKey) {
            var key = typeof itemOrKey === "string" ? itemOrKey : getRelatedKey(itemOrKey);
            if (!key) return false;
            ignoredRelated.add(key);
            return true;
        }

        function undoIgnoreRelated(itemOrKey) {
            var key = typeof itemOrKey === "string" ? itemOrKey : getRelatedKey(itemOrKey);
            if (!key) return false;
            return ignoredRelated.delete(key);
        }

        function isRelatedIgnored(itemOrKey) {
            var key = typeof itemOrKey === "string" ? itemOrKey : getRelatedKey(itemOrKey);
            return Boolean(key && ignoredRelated.has(key));
        }

        function undoAllIgnoredRelated() {
            var count = ignoredRelated.size;
            ignoredRelated.clear();
            return count;
        }

        function getIgnoredRelatedCount() {
            return ignoredRelated.size;
        }

        function undoAllIgnored() {
            return undoAllIgnoredTags() + undoAllIgnoredRelated();
        }

        function getAdoptableTags(currentSelectedTags) {
            if (!state.lastResponse) return [];
            var caps = state.lastResponse.capabilities || {};
            if (caps.tag_suggestions_enabled === false) return [];
            var rawTags = Array.isArray(state.lastResponse.tags) ? state.lastResponse.tags : [];
            var selectedSet = new Set();
            var curList = Array.isArray(currentSelectedTags) ? currentSelectedTags : [];
            for (var i = 0; i < curList.length; i += 1) {
                var k = normalizeTagKey(curList[i]);
                if (k) selectedSet.add(k);
            }
            var out = [];
            var seen = new Set();
            for (var j = 0; j < rawTags.length; j += 1) {
                var item = rawTags[j];
                if (!item || !item.name) continue;
                var tagName = String(item.name).trim();
                var tagKey = tagName.toLowerCase();
                if (!tagKey || seen.has(tagKey)) continue;
                if (ignoredTags.has(tagKey) || selectedSet.has(tagKey)) continue;
                seen.add(tagKey);
                out.push(item);
            }
            return out;
        }

        function canAdoptAll(currentSelectedTags) {
            if (state.stale || state.loading) return false;
            return getAdoptableTags(currentSelectedTags).length > 0;
        }

        return {
            getState: getState,
            beginRequest: beginRequest,
            failRequest: failRequest,
            commitResponse: commitResponse,
            markStale: markStale,
            syncActiveSignature: syncActiveSignature,
            ignoreTag: ignoreTag,
            undoIgnoreTag: undoIgnoreTag,
            isTagIgnored: isTagIgnored,
            undoAllIgnoredTags: undoAllIgnoredTags,
            getIgnoredTagCount: getIgnoredTagCount,
            ignoreRelated: ignoreRelated,
            undoIgnoreRelated: undoIgnoreRelated,
            isRelatedIgnored: isRelatedIgnored,
            undoAllIgnoredRelated: undoAllIgnoredRelated,
            getIgnoredRelatedCount: getIgnoredRelatedCount,
            undoAllIgnored: undoAllIgnored,
            getAdoptableTags: getAdoptableTags,
            canAdoptAll: canAdoptAll
        };
    }

    function getCsrfToken(doc) {
        if (!doc) return "";
        var form = findEditForm(doc);
        var inp = queryInScope(form, doc, 'input[name="csrfmiddlewaretoken"]');
        if (inp && inp.value) return String(inp.value);
        var cookieStr = String(doc.cookie || "");
        var match = cookieStr.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        if (!match) return "";
        try {
            return decodeURIComponent(match[1]);
        } catch (_err) {
            return "";
        }
    }

    function createSvgIcon(doc, iconName, extraClass) {
        var ns = "http://www.w3.org/2000/svg";
        var createEl = typeof doc.createElementNS === "function"
            ? function (tag) { return doc.createElementNS(ns, tag); }
            : function (tag) { return doc.createElement(tag); };

        var svg = createEl("svg");
        svg.setAttribute("width", "16");
        svg.setAttribute("height", "16");
        svg.setAttribute("viewBox", "0 0 16 16");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.6");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", extraClass ? ("cs-icon " + extraClass) : "cs-icon");

        function addPath(d) {
            var p = createEl("path");
            p.setAttribute("d", d);
            svg.appendChild(p);
        }

        function addCircle(cx, cy, r) {
            var c = createEl("circle");
            c.setAttribute("cx", String(cx));
            c.setAttribute("cy", String(cy));
            c.setAttribute("r", String(r));
            svg.appendChild(c);
        }

        if (iconName === "chevron") {
            addPath("M6 3.5L10.5 8L6 12.5");
        } else if (iconName === "tag") {
            addPath("M2.5 8.5V3.5A1 1 0 0 1 3.5 2.5H8.5L13.5 7.5L8.5 12.5L2.5 8.5Z");
            addCircle(5.5, 5.5, 0.8);
        } else if (iconName === "link") {
            addPath("M6.5 9.5L9.5 6.5");
            addPath("M8.8 4.2L10.2 2.8A2.5 2.5 0 0 1 13.7 6.3L12.3 7.7");
            addPath("M7.2 11.8L5.8 13.2A2.5 2.5 0 0 1 2.3 9.7L3.7 8.3");
        } else if (iconName === "refresh") {
            addPath("M13.2 8A5.2 5.2 0 1 1 11.7 4.3");
            addPath("M11.7 2.2V4.8H9.1");
        } else if (iconName === "warning") {
            addPath("M8 2.2L14.2 13H1.8L8 2.2Z");
            addPath("M8 6.2V9.4");
            addPath("M8 11.4H8.01");
        } else if (iconName === "info") {
            addCircle(8, 8, 5.8);
            addPath("M8 7.3V10.8");
            addPath("M8 5.1H8.01");
        } else if (iconName === "check") {
            addPath("M3.5 8.3L6.6 11.4L12.7 4.8");
        } else if (iconName === "external") {
            addPath("M9.5 2.8H13.2V6.5");
            addPath("M6.8 9.2L13.2 2.8");
            addPath("M11.8 9.2V12.5A1 1 0 0 1 10.8 13.5H3.5A1 1 0 0 1 2.5 12.5V5.2A1 1 0 0 1 3.5 4.2H6.8");
        }
        return svg;
    }

    function clearNode(el) {
        while (el && el.firstChild) {
            el.removeChild(el.firstChild);
        }
    }

    function formatTypeKey(typeKey) {
        var low = String(typeKey || "").trim().toLowerCase();
        return TYPE_KEY_LABELS[low] || (low ? String(typeKey) : "");
    }

    function resolveMountPosition(doc, panel) {
        var form = findEditForm(doc);
        if (form) {
            var slimInForm = typeof form.querySelector === "function" ? form.querySelector(".w-slim-header") : null;
            if (slimInForm && slimInForm.parentNode && typeof slimInForm.parentNode.insertBefore === "function") {
                slimInForm.parentNode.insertBefore(panel, slimInForm.nextSibling || null);
                return;
            }
            if (form.parentNode && typeof form.parentNode.insertBefore === "function") {
                form.parentNode.insertBefore(panel, form);
                return;
            }
            if (typeof form.insertBefore === "function") {
                form.insertBefore(panel, form.firstChild || null);
                return;
            }
        }
        var mainEl =
            (typeof doc.getElementById === "function" && doc.getElementById("main")) ||
            (typeof doc.querySelector === "function" && doc.querySelector("main"));
        if (mainEl) {
            var slimInMain = typeof mainEl.querySelector === "function" ? mainEl.querySelector(".w-slim-header") : null;
            if (slimInMain && slimInMain.parentNode && typeof slimInMain.parentNode.insertBefore === "function") {
                slimInMain.parentNode.insertBefore(panel, slimInMain.nextSibling || null);
                return;
            }
            if (typeof mainEl.insertBefore === "function") {
                mainEl.insertBefore(panel, mainEl.firstChild || null);
                return;
            }
        }
        if (doc.body && typeof doc.body.appendChild === "function") {
            doc.body.appendChild(panel);
        }
    }

    /**
     * 挂载编辑页标签建议与相关文章候选面板。
     * 若缺少配置、非编辑/新建路由或缺少 fetch，则静默返回 null。
     */
    function mountContentSuggestions(options) {
        var opts = options && typeof options === "object" ? options : {};
        var win = opts.window || (typeof window !== "undefined" ? window : globalRoot);
        var doc = opts.document || (typeof document !== "undefined" ? document : null);
        if (!doc) return null;

        var config = opts.config || (win && win.CONTENT_SUGGESTIONS_CONFIG) || null;
        if (!config || typeof config.previewUrl !== "string" || !config.previewUrl.trim()) {
            return null;
        }

        var pathname = typeof opts.pathname === "string"
            ? opts.pathname
            : (win && win.location && typeof win.location.pathname === "string" ? win.location.pathname : "");
        var routeCtx = parseEditorContext(pathname);
        if (!routeCtx) return null;

        var fetchFn = opts.fetch || (win && typeof win.fetch === "function" ? win.fetch.bind(win) : null);
        if (typeof fetchFn !== "function") return null;

        if (typeof doc.querySelector === "function" && doc.querySelector("[data-cs-panel]")) {
            return null;
        }

        var AbortCtor = opts.AbortController || (win && win.AbortController) || (typeof AbortController !== "undefined" ? AbortController : null);
        var store = createSuggestionStore({
            window: win,
            sessionNonce: opts.sessionNonce
        });
        var expanded = false;
        var activeController = null;
        var isApplyingTag = false;
        var editForm = findEditForm(doc);

        // ====================================================================
        // 1. 纯 DOM API 构建面板结构（默认折叠，严禁内联 style 与 innerHTML）
        // ====================================================================
        var panel = doc.createElement("section");
        panel.className = "cs-panel";
        panel.setAttribute("data-cs-panel", "true");
        panel.setAttribute("aria-labelledby", "cs-panel-heading");

        var header = doc.createElement("div");
        header.className = "cs-header";

        var headerMain = doc.createElement("div");
        headerMain.className = "cs-header-main";

        var toggleBtn = doc.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "cs-toggle-btn";
        toggleBtn.setAttribute("data-cs-toggle", "true");
        toggleBtn.setAttribute("aria-expanded", "false");
        toggleBtn.setAttribute("aria-controls", "cs-panel-body");
        toggleBtn.setAttribute("aria-label", "展开标签与相关文章建议面板");
        toggleBtn.appendChild(createSvgIcon(doc, "chevron", "cs-chevron"));
        toggleBtn.appendChild(createSvgIcon(doc, "tag"));
        var headingSpan = doc.createElement("span");
        headingSpan.id = "cs-panel-heading";
        headingSpan.className = "cs-title";
        headingSpan.textContent = "标签与相关建议";
        toggleBtn.appendChild(headingSpan);
        headerMain.appendChild(toggleBtn);

        var headerHint = doc.createElement("span");
        headerHint.className = "cs-header-hint";
        headerHint.textContent = "按需获取站内词库标签与相关候选，不自动保存草稿";
        headerMain.appendChild(headerHint);
        header.appendChild(headerMain);

        var headerActions = doc.createElement("div");
        headerActions.className = "cs-header-actions";

        var statusPill = doc.createElement("span");
        statusPill.className = "cs-status-pill";
        statusPill.setAttribute("data-cs-status-pill", "true");
        statusPill.hidden = true;
        headerActions.appendChild(statusPill);

        var refreshBtn = doc.createElement("button");
        refreshBtn.type = "button";
        refreshBtn.className = "cs-btn cs-btn--primary";
        refreshBtn.setAttribute("data-cs-refresh", "true");
        refreshBtn.setAttribute("aria-label", "获取或刷新标签与相关文章建议");
        refreshBtn.hidden = true;
        refreshBtn.appendChild(createSvgIcon(doc, "refresh", "cs-icon--sm"));
        var refreshLabel = doc.createElement("span");
        refreshLabel.setAttribute("data-cs-refresh-label", "true");
        refreshLabel.textContent = "获取建议";
        refreshBtn.appendChild(refreshLabel);
        headerActions.appendChild(refreshBtn);

        header.appendChild(headerActions);
        panel.appendChild(header);

        // Body（默认折叠 hidden）
        var bodyEl = doc.createElement("div");
        bodyEl.id = "cs-panel-body";
        bodyEl.className = "cs-body";
        bodyEl.setAttribute("data-cs-body", "true");
        bodyEl.hidden = true;

        var liveRegion = doc.createElement("div");
        liveRegion.className = "cs-sr-only";
        liveRegion.setAttribute("data-cs-live", "true");
        liveRegion.setAttribute("role", "status");
        liveRegion.setAttribute("aria-live", "polite");
        liveRegion.setAttribute("aria-atomic", "true");
        bodyEl.appendChild(liveRegion);

        // 陈旧提示横幅
        var staleBanner = doc.createElement("div");
        staleBanner.className = "cs-banner cs-banner--warn";
        staleBanner.setAttribute("data-cs-stale-banner", "true");
        staleBanner.hidden = true;
        var staleContent = doc.createElement("div");
        staleContent.className = "cs-banner-content";
        staleContent.appendChild(createSvgIcon(doc, "warning", "cs-icon--sm"));
        var staleText = doc.createElement("p");
        staleText.className = "cs-banner-text";
        staleText.setAttribute("data-cs-stale-text", "true");
        staleText.textContent = "表单已更新，请重新刷新建议。";
        staleContent.appendChild(staleText);
        staleBanner.appendChild(staleContent);
        var staleRefreshBtn = doc.createElement("button");
        staleRefreshBtn.type = "button";
        staleRefreshBtn.className = "cs-btn cs-btn--secondary cs-btn--sm";
        staleRefreshBtn.setAttribute("data-cs-stale-refresh", "true");
        staleRefreshBtn.setAttribute("aria-label", "重新刷新建议");
        staleRefreshBtn.textContent = "重新刷新";
        staleBanner.appendChild(staleRefreshBtn);
        bodyEl.appendChild(staleBanner);

        // 警告/降级/错误提示区
        var noticesBox = doc.createElement("div");
        noticesBox.className = "cs-notices";
        noticesBox.setAttribute("data-cs-notices", "true");
        noticesBox.hidden = true;
        bodyEl.appendChild(noticesBox);

        // 初始空态
        var idleBox = doc.createElement("div");
        idleBox.className = "cs-empty-state";
        idleBox.setAttribute("data-cs-idle", "true");
        var idleText = doc.createElement("p");
        idleText.className = "cs-empty-text";
        idleText.textContent = "基于当前编辑区标题、摘要与正文纯文本，匹配站内已有标签词库并推荐相关文章候选。";
        idleBox.appendChild(idleText);
        var idleFetchBtn = doc.createElement("button");
        idleFetchBtn.type = "button";
        idleFetchBtn.className = "cs-btn cs-btn--primary";
        idleFetchBtn.setAttribute("data-cs-idle-fetch", "true");
        idleFetchBtn.setAttribute("aria-label", "获取建议");
        idleFetchBtn.textContent = "获取建议";
        idleBox.appendChild(idleFetchBtn);
        bodyEl.appendChild(idleBox);

        // 结果双栏区
        var resultsGrid = doc.createElement("div");
        resultsGrid.className = "cs-grid";
        resultsGrid.setAttribute("data-cs-results", "true");
        resultsGrid.hidden = true;

        // 左栏：标签建议
        var tagsSection = doc.createElement("section");
        tagsSection.className = "cs-section";
        tagsSection.setAttribute("data-cs-tags-section", "true");
        tagsSection.setAttribute("aria-labelledby", "cs-tags-title");

        var tagsHead = doc.createElement("div");
        tagsHead.className = "cs-section-head";
        var tagsTitleWrap = doc.createElement("div");
        tagsTitleWrap.className = "cs-section-title-wrap";
        tagsTitleWrap.appendChild(createSvgIcon(doc, "tag", "cs-icon--sm"));
        var tagsTitle = doc.createElement("h3");
        tagsTitle.id = "cs-tags-title";
        tagsTitle.className = "cs-section-title";
        tagsTitle.textContent = "标签建议";
        tagsTitleWrap.appendChild(tagsTitle);
        var tagsCount = doc.createElement("span");
        tagsCount.className = "cs-count";
        tagsCount.setAttribute("data-cs-tags-count", "true");
        tagsCount.textContent = "0";
        tagsTitleWrap.appendChild(tagsCount);
        tagsHead.appendChild(tagsTitleWrap);

        var tagsActions = doc.createElement("div");
        tagsActions.className = "cs-section-actions";
        var adoptAllBtn = doc.createElement("button");
        adoptAllBtn.type = "button";
        adoptAllBtn.className = "cs-btn cs-btn--secondary cs-btn--sm";
        adoptAllBtn.setAttribute("data-cs-adopt-all", "true");
        adoptAllBtn.setAttribute("aria-label", "全部采纳未被忽略的建议标签");
        adoptAllBtn.textContent = "全部采纳建议";
        adoptAllBtn.disabled = true;
        tagsActions.appendChild(adoptAllBtn);

        var undoTagsBtn = doc.createElement("button");
        undoTagsBtn.type = "button";
        undoTagsBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
        undoTagsBtn.setAttribute("data-cs-undo-tags", "true");
        undoTagsBtn.setAttribute("aria-label", "撤销全部已忽略标签");
        undoTagsBtn.textContent = "撤销忽略";
        undoTagsBtn.hidden = true;
        tagsActions.appendChild(undoTagsBtn);
        tagsHead.appendChild(tagsActions);
        tagsSection.appendChild(tagsHead);

        var tagsList = doc.createElement("div");
        tagsList.className = "cs-list";
        tagsList.setAttribute("data-cs-tags-list", "true");
        tagsSection.appendChild(tagsList);
        resultsGrid.appendChild(tagsSection);

        // 右栏：相关文章候选
        var relatedSection = doc.createElement("section");
        relatedSection.className = "cs-section";
        relatedSection.setAttribute("data-cs-related-section", "true");
        relatedSection.setAttribute("aria-labelledby", "cs-related-title");

        var relatedHead = doc.createElement("div");
        relatedHead.className = "cs-section-head";
        var relatedTitleWrap = doc.createElement("div");
        relatedTitleWrap.className = "cs-section-title-wrap";
        relatedTitleWrap.appendChild(createSvgIcon(doc, "link", "cs-icon--sm"));
        var relatedTitle = doc.createElement("h3");
        relatedTitle.id = "cs-related-title";
        relatedTitle.className = "cs-section-title";
        relatedTitle.textContent = "相关文章候选";
        relatedTitleWrap.appendChild(relatedTitle);
        var relatedCount = doc.createElement("span");
        relatedCount.className = "cs-count";
        relatedCount.setAttribute("data-cs-related-count", "true");
        relatedCount.textContent = "0";
        relatedTitleWrap.appendChild(relatedCount);
        relatedHead.appendChild(relatedTitleWrap);

        var relatedActions = doc.createElement("div");
        relatedActions.className = "cs-section-actions";
        var undoRelatedBtn = doc.createElement("button");
        undoRelatedBtn.type = "button";
        undoRelatedBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
        undoRelatedBtn.setAttribute("data-cs-undo-related", "true");
        undoRelatedBtn.setAttribute("aria-label", "撤销全部已忽略相关文章候选");
        undoRelatedBtn.textContent = "撤销忽略";
        undoRelatedBtn.hidden = true;
        relatedActions.appendChild(undoRelatedBtn);
        relatedHead.appendChild(relatedActions);
        relatedSection.appendChild(relatedHead);

        var relatedList = doc.createElement("div");
        relatedList.className = "cs-list";
        relatedList.setAttribute("data-cs-related-list", "true");
        relatedSection.appendChild(relatedList);
        resultsGrid.appendChild(relatedSection);

        bodyEl.appendChild(resultsGrid);

        // 底部说明
        var footer = doc.createElement("div");
        footer.className = "cs-footer";
        var footerNote = doc.createElement("p");
        footerNote.className = "cs-footer-note";
        footerNote.textContent = "采纳标签仅追加到当前表单标签栏，绝不覆盖已有标签或自动保存；忽略状态仅保留在本次页面会话内。";
        footer.appendChild(footerNote);
        var undoAllBtn = doc.createElement("button");
        undoAllBtn.type = "button";
        undoAllBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
        undoAllBtn.setAttribute("data-cs-undo-all", "true");
        undoAllBtn.setAttribute("aria-label", "撤销本次会话全部忽略项");
        undoAllBtn.textContent = "撤销全部忽略";
        undoAllBtn.hidden = true;
        footer.appendChild(undoAllBtn);
        bodyEl.appendChild(footer);

        panel.appendChild(bodyEl);
        resolveMountPosition(doc, panel);

        // ====================================================================
        // 2. 状态渲染与交互逻辑
        // ====================================================================
        function announce(message) {
            liveRegion.textContent = String(message || "");
        }

        function getTagInputEl() {
            return queryInScope(editForm, doc, '#id_tags, [name="tags"]');
        }

        function getCurrentSelectedTags() {
            return readTagsFromInput(getTagInputEl(), win);
        }

        function renderNotices(st) {
            clearNode(noticesBox);
            var items = [];
            if (st.lastError) {
                items.push({ tone: "danger", text: st.lastError });
            }
            if (st.lastResponse) {
                if (st.lastResponse.degraded) {
                    items.push({
                        tone: "warn",
                        text: "当前建议处于降级模式，已返回可用候选，部分匹配信息可能不完整。"
                    });
                }
                var warnings = Array.isArray(st.lastResponse.warnings) ? st.lastResponse.warnings : [];
                for (var i = 0; i < warnings.length; i += 1) {
                    var wText = String(warnings[i] || "").trim();
                    if (wText) items.push({ tone: "warn", text: wText });
                }
            }
            if (items.length === 0) {
                noticesBox.hidden = true;
                return;
            }
            noticesBox.hidden = false;
            for (var j = 0; j < items.length; j += 1) {
                var entry = items[j];
                var banner = doc.createElement("div");
                banner.className = "cs-banner cs-banner--" + entry.tone;
                banner.setAttribute("data-cs-notice", entry.tone);
                var content = doc.createElement("div");
                content.className = "cs-banner-content";
                content.appendChild(createSvgIcon(doc, "warning", "cs-icon--sm"));
                var p = doc.createElement("p");
                p.className = "cs-banner-text";
                p.textContent = entry.text;
                content.appendChild(p);
                banner.appendChild(content);
                noticesBox.appendChild(banner);
            }
        }

        function renderTagsColumn(st, selectedTags) {
            clearNode(tagsList);
            var data = st.lastResponse || {};
            var caps = data.capabilities || {};
            var rawTags = Array.isArray(data.tags) ? data.tags : [];
            var selectedSet = new Set(selectedTags.map(function (t) { return normalizeTagKey(t); }));

            if (caps.tag_suggestions_enabled === false) {
                tagsCount.textContent = "0";
                adoptAllBtn.disabled = true;
                undoTagsBtn.hidden = true;
                var disabledNote = doc.createElement("div");
                disabledNote.className = "cs-capability-note";
                disabledNote.appendChild(createSvgIcon(doc, "info", "cs-icon--sm"));
                var noteSpan = doc.createElement("span");
                noteSpan.textContent = "当前页面类型未启用标签建议。";
                disabledNote.appendChild(noteSpan);
                tagsList.appendChild(disabledNote);
                return;
            }

            var visibleActiveCount = 0;
            var ignoredCountInList = 0;
            for (var i = 0; i < rawTags.length; i += 1) {
                var item = rawTags[i];
                if (!item || !item.name) continue;
                if (store.isTagIgnored(item)) {
                    ignoredCountInList += 1;
                } else {
                    visibleActiveCount += 1;
                }
            }
            tagsCount.textContent = String(visibleActiveCount);
            adoptAllBtn.disabled = !store.canAdoptAll(selectedTags);
            undoTagsBtn.hidden = ignoredCountInList === 0;

            if (rawTags.length === 0) {
                var emptyP = doc.createElement("p");
                emptyP.className = "cs-list-empty";
                emptyP.textContent = "暂未匹配到站内词库标签，可补充标题、摘要或正文后重新刷新。";
                tagsList.appendChild(emptyP);
                return;
            }

            for (var j = 0; j < rawTags.length; j += 1) {
                (function (tagItem) {
                    if (!tagItem || !tagItem.name) return;
                    var tagName = String(tagItem.name).trim();
                    if (!tagName) return;
                    var tagKey = tagName.toLowerCase();
                    var ignored = store.isTagIgnored(tagKey);
                    var alreadySelected = selectedSet.has(tagKey);

                    var row = doc.createElement("article");
                    row.className = "cs-item" + (ignored ? " cs-item--ignored" : "");
                    row.setAttribute("data-cs-tag-item", tagKey);

                    var main = doc.createElement("div");
                    main.className = "cs-item-main";

                    var titleRow = doc.createElement("div");
                    titleRow.className = "cs-item-title-row";
                    var nameSpan = doc.createElement("span");
                    nameSpan.className = "cs-tag-name";
                    nameSpan.textContent = tagName;
                    titleRow.appendChild(nameSpan);

                    if (ignored) {
                        var igState = doc.createElement("span");
                        igState.className = "cs-state-label";
                        igState.textContent = "已忽略";
                        titleRow.appendChild(igState);
                    } else if (alreadySelected) {
                        var selState = doc.createElement("span");
                        selState.className = "cs-state-label cs-state-label--selected";
                        selState.textContent = "已选";
                        titleRow.appendChild(selState);
                    }
                    main.appendChild(titleRow);

                    if (!ignored) {
                        var metaParts = [];
                        if (typeof tagItem.score === "number" && isFinite(tagItem.score)) {
                            metaParts.push("匹配度 " + tagItem.score.toFixed(1));
                        }
                        if (typeof tagItem.exact_count === "number" && isFinite(tagItem.exact_count) && tagItem.exact_count > 0) {
                            metaParts.push("命中 " + Math.floor(tagItem.exact_count) + " 次");
                        }
                        if (metaParts.length > 0) {
                            var metaEl = doc.createElement("div");
                            metaEl.className = "cs-item-meta";
                            metaEl.textContent = metaParts.join(" · ");
                            main.appendChild(metaEl);
                        }
                        if (tagItem.evidence) {
                            var evEl = doc.createElement("p");
                            evEl.className = "cs-item-evidence";
                            evEl.textContent = String(tagItem.evidence);
                            main.appendChild(evEl);
                        }
                    }
                    row.appendChild(main);

                    var actions = doc.createElement("div");
                    actions.className = "cs-item-actions";
                    if (ignored) {
                        var undoBtn = doc.createElement("button");
                        undoBtn.type = "button";
                        undoBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
                        undoBtn.setAttribute("data-cs-tag-undo", tagKey);
                        undoBtn.setAttribute("aria-label", "撤销忽略标签 " + tagName);
                        undoBtn.textContent = "撤销";
                        undoBtn.addEventListener("click", function () {
                            store.undoIgnoreTag(tagKey);
                            announce("已恢复标签建议：" + tagName);
                            render();
                        });
                        actions.appendChild(undoBtn);
                    } else {
                        var adoptBtn = doc.createElement("button");
                        adoptBtn.type = "button";
                        adoptBtn.className = "cs-btn cs-btn--primary cs-btn--sm";
                        adoptBtn.setAttribute("data-cs-tag-adopt", tagKey);
                        if (alreadySelected) {
                            adoptBtn.disabled = true;
                            adoptBtn.textContent = "已选";
                            adoptBtn.setAttribute("aria-label", "标签 " + tagName + " 已在当前文章标签中");
                        } else {
                            adoptBtn.disabled = Boolean(st.stale || st.loading);
                            adoptBtn.textContent = "采纳";
                            adoptBtn.setAttribute(
                                "aria-label",
                                st.stale
                                    ? ("表单已更新，请先刷新后再采纳标签 " + tagName)
                                    : ("采纳标签 " + tagName)
                            );
                            adoptBtn.addEventListener("click", function () {
                                adoptTag(tagName);
                            });
                        }
                        actions.appendChild(adoptBtn);

                        var ignoreBtn = doc.createElement("button");
                        ignoreBtn.type = "button";
                        ignoreBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
                        ignoreBtn.setAttribute("data-cs-tag-ignore", tagKey);
                        ignoreBtn.setAttribute("aria-label", "忽略标签 " + tagName);
                        ignoreBtn.textContent = "忽略";
                        ignoreBtn.addEventListener("click", function () {
                            store.ignoreTag(tagKey);
                            announce("已忽略标签建议：" + tagName);
                            render();
                        });
                        actions.appendChild(ignoreBtn);
                    }
                    row.appendChild(actions);
                    tagsList.appendChild(row);
                })(rawTags[j]);
            }
        }

        function renderRelatedColumn(st) {
            clearNode(relatedList);
            var data = st.lastResponse || {};
            var caps = data.capabilities || {};

            if (caps.auto_related_enabled === false) {
                relatedCount.textContent = "0";
                undoRelatedBtn.hidden = true;
                var noteBox = doc.createElement("div");
                noteBox.className = "cs-capability-note";
                noteBox.setAttribute("data-cs-manual-related-note", "true");
                noteBox.appendChild(createSvgIcon(doc, "info", "cs-icon--sm"));
                var noteText = doc.createElement("span");
                noteText.textContent = caps.manual_related_supported
                    ? "此类型继续使用下方人工关联（GuideRelatedPage），不会写入自动候选。"
                    : "当前页面类型未启用自动相关文章候选。";
                noteBox.appendChild(noteText);
                relatedList.appendChild(noteBox);
                return;
            }

            var rawRelated = Array.isArray(data.related) ? data.related : [];
            var activeCount = 0;
            var ignoredCountInList = 0;
            for (var i = 0; i < rawRelated.length; i += 1) {
                var item = rawRelated[i];
                if (!item || !item.title) continue;
                if (store.isRelatedIgnored(item)) {
                    ignoredCountInList += 1;
                } else {
                    activeCount += 1;
                }
            }
            relatedCount.textContent = String(activeCount);
            undoRelatedBtn.hidden = ignoredCountInList === 0;

            if (rawRelated.length === 0) {
                var emptyP = doc.createElement("p");
                emptyP.className = "cs-list-empty";
                emptyP.textContent = "暂未找到相关文章候选，可完善标题、摘要或采纳标签后重新刷新。";
                relatedList.appendChild(emptyP);
                return;
            }

            for (var j = 0; j < rawRelated.length; j += 1) {
                (function (relItem) {
                    if (!relItem || !relItem.title) return;
                    var titleText = String(relItem.title).trim();
                    if (!titleText) return;
                    var relKey = getRelatedKey(relItem);
                    var ignored = store.isRelatedIgnored(relKey);

                    var row = doc.createElement("article");
                    row.className = "cs-item" + (ignored ? " cs-item--ignored" : "");
                    row.setAttribute("data-cs-related-item", relKey);

                    var main = doc.createElement("div");
                    main.className = "cs-item-main";

                    var titleRow = doc.createElement("div");
                    titleRow.className = "cs-item-title-row";

                    if (!ignored && isSafeRelativeUrl(relItem.url)) {
                        var link = doc.createElement("a");
                        link.className = "cs-related-link";
                        link.setAttribute("href", relItem.url);
                        link.setAttribute("target", "_blank");
                        link.setAttribute("rel", "noopener noreferrer");
                        link.setAttribute("aria-label", "在新标签页预览相关文章：" + titleText);
                        var linkLabel = doc.createElement("span");
                        linkLabel.textContent = titleText;
                        link.appendChild(linkLabel);
                        link.appendChild(createSvgIcon(doc, "external", "cs-icon--sm"));
                        titleRow.appendChild(link);
                    } else {
                        var plainTitle = doc.createElement("span");
                        plainTitle.className = "cs-related-title";
                        plainTitle.textContent = titleText;
                        titleRow.appendChild(plainTitle);
                    }

                    if (ignored) {
                        var igLabel = doc.createElement("span");
                        igLabel.className = "cs-state-label";
                        igLabel.textContent = "已忽略";
                        titleRow.appendChild(igLabel);
                    }
                    main.appendChild(titleRow);

                    if (!ignored) {
                        var metaParts = [];
                        if (relItem.reason_label) metaParts.push(String(relItem.reason_label));
                        var typeLabel = formatTypeKey(relItem.type_key);
                        if (typeLabel) metaParts.push(typeLabel);
                        if (relItem.authored_on) metaParts.push(String(relItem.authored_on));
                        if (metaParts.length > 0) {
                            var metaEl = doc.createElement("div");
                            metaEl.className = "cs-item-meta";
                            metaEl.textContent = metaParts.join(" · ");
                            main.appendChild(metaEl);
                        }
                    }
                    row.appendChild(main);

                    var actions = doc.createElement("div");
                    actions.className = "cs-item-actions";
                    if (ignored) {
                        var undoBtn = doc.createElement("button");
                        undoBtn.type = "button";
                        undoBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
                        undoBtn.setAttribute("data-cs-related-undo", relKey);
                        undoBtn.setAttribute("aria-label", "撤销忽略相关文章：" + titleText);
                        undoBtn.textContent = "撤销";
                        undoBtn.addEventListener("click", function () {
                            store.undoIgnoreRelated(relKey);
                            announce("已恢复相关文章候选：" + titleText);
                            render();
                        });
                        actions.appendChild(undoBtn);
                    } else {
                        var ignoreBtn = doc.createElement("button");
                        ignoreBtn.type = "button";
                        ignoreBtn.className = "cs-btn cs-btn--ghost cs-btn--sm";
                        ignoreBtn.setAttribute("data-cs-related-ignore", relKey);
                        ignoreBtn.setAttribute("aria-label", "忽略相关文章：" + titleText);
                        ignoreBtn.textContent = "忽略";
                        ignoreBtn.addEventListener("click", function () {
                            store.ignoreRelated(relKey);
                            announce("已忽略相关文章候选：" + titleText);
                            render();
                        });
                        actions.appendChild(ignoreBtn);
                    }
                    row.appendChild(actions);
                    relatedList.appendChild(row);
                })(rawRelated[j]);
            }
        }

        function render() {
            var st = store.getState();
            var selectedTags = getCurrentSelectedTags();

            if (panel.classList) {
                panel.classList.toggle("is-expanded", expanded);
            }
            bodyEl.hidden = !expanded;
            toggleBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
            toggleBtn.setAttribute(
                "aria-label",
                expanded ? "折叠标签与相关文章建议面板" : "展开标签与相关文章建议面板"
            );

            refreshBtn.hidden = !expanded;
            refreshBtn.disabled = Boolean(st.loading);
            idleFetchBtn.disabled = Boolean(st.loading);
            staleRefreshBtn.disabled = Boolean(st.loading);
            refreshLabel.textContent = st.loading ? "加载中…" : (st.lastResponse ? "刷新建议" : "获取建议");

            // 状态胶囊
            if (st.loading) {
                statusPill.hidden = false;
                statusPill.className = "cs-status-pill";
                statusPill.textContent = "正在分析…";
            } else if (st.stale && st.lastResponse) {
                statusPill.hidden = false;
                statusPill.className = "cs-status-pill cs-status-pill--warn";
                statusPill.textContent = "表单已更新";
            } else if (st.lastResponse) {
                statusPill.hidden = false;
                statusPill.className = "cs-status-pill cs-status-pill--ok";
                statusPill.textContent = "建议已就绪";
            } else {
                statusPill.hidden = true;
                statusPill.textContent = "";
            }

            // 陈旧提示横幅
            if (st.stale && st.lastResponse) {
                staleBanner.hidden = false;
                staleText.textContent = st.staleReason || "表单已更新，请重新刷新建议。";
            } else {
                staleBanner.hidden = true;
            }

            renderNotices(st);

            if (!st.lastResponse) {
                idleBox.hidden = false;
                resultsGrid.hidden = true;
                adoptAllBtn.disabled = true;
                undoAllBtn.hidden = true;
                return;
            }

            idleBox.hidden = true;
            resultsGrid.hidden = false;

            renderTagsColumn(st, selectedTags);
            renderRelatedColumn(st);

            var totalIgnored = store.getIgnoredTagCount() + store.getIgnoredRelatedCount();
            undoAllBtn.hidden = totalIgnored === 0;
        }

        function setExpanded(nextExpanded, restoreFocus) {
            expanded = Boolean(nextExpanded);
            render();
            if (!expanded && restoreFocus && typeof toggleBtn.focus === "function") {
                toggleBtn.focus();
            }
        }

        // 采纳前复核实时表单签名，防止静默 DOM/富文本修改绕过 input/change 监听
        function ensureFreshBeforeAdopt(st) {
            if (!st || !st.lastResponse || st.stale || st.loading) {
                return false;
            }
            var liveSignature = computeSnapshotSignature(extractSnapshotFromDocument(doc, win));
            if (liveSignature !== st.activeSignature) {
                store.markStale("表单已更新，请重新刷新建议。");
                render();
                announce("表单已更新，请重新刷新建议。");
                return false;
            }
            return true;
        }

        function adoptTag(tagName) {
            var st = store.getState();
            if (!ensureFreshBeforeAdopt(st)) return { added: [] };
            var tagInput = getTagInputEl();
            if (!tagInput) return { added: [] };
            isApplyingTag = true;
            var res;
            try {
                res = applyTagsToInput(tagInput, [tagName], win);
                var updatedSnap = extractSnapshotFromDocument(doc, win);
                store.syncActiveSignature(computeSnapshotSignature(updatedSnap));
            } finally {
                isApplyingTag = false;
            }
            if (res.added.length > 0) {
                announce("已追加标签：" + res.added.join("、"));
            }
            render();
            return res;
        }

        function adoptAllTags() {
            var st = store.getState();
            if (!ensureFreshBeforeAdopt(st)) return { added: [] };
            var tagInput = getTagInputEl();
            if (!tagInput) return { added: [] };
            var adoptable = store.getAdoptableTags(getCurrentSelectedTags());
            if (adoptable.length === 0) return { added: [] };
            var names = adoptable.map(function (t) { return t.name; });
            isApplyingTag = true;
            var res;
            try {
                res = applyTagsToInput(tagInput, names, win);
                var updatedSnap = extractSnapshotFromDocument(doc, win);
                store.syncActiveSignature(computeSnapshotSignature(updatedSnap));
            } finally {
                isApplyingTag = false;
            }
            if (res.added.length > 0) {
                announce("已追加 " + res.added.length + " 个建议标签：" + res.added.join("、"));
            }
            render();
            return res;
        }

        function fetchSuggestions() {
            if (activeController && typeof activeController.abort === "function") {
                activeController.abort();
            }
            activeController = AbortCtor ? new AbortCtor() : null;

            var snapshot = extractSnapshotFromDocument(doc, win);
            var sentSignature = computeSnapshotSignature(snapshot);
            var reqMeta = store.beginRequest(sentSignature);
            var mySeq = reqMeta.requestSeq;

            var payload = {
                page_id: routeCtx.pageId,
                parent_id: routeCtx.parentId,
                app_label: routeCtx.appLabel,
                model: routeCtx.model,
                session_nonce: reqMeta.sessionNonce,
                include: ["tags", "related"],
                snapshot: snapshot
            };

            render();
            announce("正在获取标签与相关文章建议…");

            var headers = {
                "Content-Type": "application/json",
                "Accept": "application/json"
            };
            var csrf = getCsrfToken(doc);
            if (csrf) {
                headers["X-CSRFToken"] = csrf;
            }

            var fetchInit = {
                method: "POST",
                credentials: "same-origin",
                headers: headers,
                body: JSON.stringify(payload)
            };
            if (activeController && activeController.signal) {
                fetchInit.signal = activeController.signal;
            }

            var fetchPromise;
            try {
                fetchPromise = Promise.resolve(fetchFn(config.previewUrl, fetchInit));
            } catch (syncErr) {
                fetchPromise = Promise.reject(syncErr);
            }

            return fetchPromise
                .then(function (resp) {
                    if (mySeq !== store.getState().requestSeq) {
                        return { discarded: true, reason: "superseded" };
                    }
                    return resp.json().then(
                        function (data) {
                            return { httpOk: Boolean(resp.ok), status: resp.status, data: data };
                        },
                        function () {
                            return { httpOk: false, status: resp.status, data: null };
                        }
                    );
                })
                .then(function (parsed) {
                    if (parsed && parsed.discarded) return parsed;
                    if (mySeq !== store.getState().requestSeq) {
                        return { discarded: true, reason: "superseded" };
                    }
                    if (!parsed || !parsed.httpOk || !parsed.data || parsed.data.ok !== true) {
                        var errMsg =
                            (parsed && parsed.data && (parsed.data.error || parsed.data.message)) ||
                            "建议服务暂时不可用，请稍后重试。";
                        store.failRequest(mySeq, errMsg);
                        render();
                        announce(errMsg);
                        return { ok: false, error: errMsg };
                    }

                    var liveSnap = extractSnapshotFromDocument(doc, win);
                    var liveSignature = computeSnapshotSignature(liveSnap);
                    var commitRes = store.commitResponse(mySeq, parsed.data, liveSignature);
                    if (!commitRes.accepted) {
                        if (commitRes.reason !== "superseded") {
                            render();
                        }
                        return { discarded: true, reason: commitRes.reason };
                    }
                    render();
                    if (commitRes.stale) {
                        announce("表单已更新，请重新刷新建议。");
                    } else {
                        var tLen = Array.isArray(parsed.data.tags) ? parsed.data.tags.length : 0;
                        var rLen = Array.isArray(parsed.data.related) ? parsed.data.related.length : 0;
                        announce("建议已更新：" + tLen + " 个标签建议，" + rLen + " 条相关文章候选。");
                    }
                    return { ok: true, stale: commitRes.stale, data: parsed.data };
                })
                .catch(function (err) {
                    if (err && err.name === "AbortError") {
                        return { discarded: true, reason: "aborted" };
                    }
                    if (mySeq !== store.getState().requestSeq) {
                        return { discarded: true, reason: "superseded" };
                    }
                    var netMsg = "请求建议接口失败，请检查网络连接或登录状态。";
                    store.failRequest(mySeq, netMsg);
                    render();
                    announce(netMsg);
                    return { ok: false, error: netMsg };
                });
        }

        // ====================================================================
        // 3. 事件绑定（含表单变更陈旧监测与 Escape 折叠归还焦点）
        // ====================================================================
        function handleFormMutation() {
            if (isApplyingTag) return;
            var st = store.getState();
            if (!st.lastResponse) return;
            var liveSignature = computeSnapshotSignature(extractSnapshotFromDocument(doc, win));
            if (liveSignature !== st.activeSignature) {
                if (!st.stale) {
                    store.markStale("表单已更新，请重新刷新建议。");
                    render();
                    announce("表单已更新，请重新刷新建议。");
                }
            }
        }

        function handleDocumentKeydown(ev) {
            if (!expanded || !ev || ev.key !== "Escape") return;
            var activeEl = doc.activeElement;
            var focusInPanel = Boolean(
                activeEl && typeof panel.contains === "function" && panel.contains(activeEl)
            );
            var neutralFocus = !activeEl || activeEl === doc.body;
            if (!focusInPanel && !neutralFocus) return;
            if (typeof ev.preventDefault === "function") ev.preventDefault();
            setExpanded(false, true);
        }

        toggleBtn.addEventListener("click", function () {
            setExpanded(!expanded, false);
        });
        refreshBtn.addEventListener("click", function () {
            fetchSuggestions();
        });
        idleFetchBtn.addEventListener("click", function () {
            fetchSuggestions();
        });
        staleRefreshBtn.addEventListener("click", function () {
            fetchSuggestions();
        });
        adoptAllBtn.addEventListener("click", function () {
            adoptAllTags();
        });
        undoTagsBtn.addEventListener("click", function () {
            store.undoAllIgnoredTags();
            announce("已恢复全部被忽略的标签建议。");
            render();
        });
        undoRelatedBtn.addEventListener("click", function () {
            store.undoAllIgnoredRelated();
            announce("已恢复全部被忽略的相关文章候选。");
            render();
        });
        undoAllBtn.addEventListener("click", function () {
            store.undoAllIgnored();
            announce("已撤销本次会话全部忽略项。");
            render();
        });

        if (editForm && typeof editForm.addEventListener === "function") {
            editForm.addEventListener("input", handleFormMutation);
            editForm.addEventListener("change", handleFormMutation);
        }
        // Wagtail 8.1.1 tag-it.js 删除标签时通过 jQuery .trigger("change") 通知，不派发原生 DOM change
        var $watchedTags = null;
        var tagInput = getTagInputEl();
        if (tagInput && win && typeof win.jQuery === "function") {
            var $tags = win.jQuery(tagInput);
            if (
                $tags &&
                typeof $tags.on === "function" &&
                typeof $tags.off === "function"
            ) {
                $watchedTags = $tags;
                $watchedTags.on(
                    "change.contentSuggestions",
                    handleFormMutation
                );
            }
        }
        if (typeof doc.addEventListener === "function") {
            doc.addEventListener("keydown", handleDocumentKeydown);
        }

        render();

        function destroy() {
            if (activeController && typeof activeController.abort === "function") {
                activeController.abort();
                activeController = null;
            }
            if (editForm && typeof editForm.removeEventListener === "function") {
                editForm.removeEventListener("input", handleFormMutation);
                editForm.removeEventListener("change", handleFormMutation);
            }
            if ($watchedTags) {
                $watchedTags.off(
                    "change.contentSuggestions",
                    handleFormMutation
                );
                $watchedTags = null;
            }
            if (typeof doc.removeEventListener === "function") {
                doc.removeEventListener("keydown", handleDocumentKeydown);
            }
            if (panel.parentNode && typeof panel.parentNode.removeChild === "function") {
                panel.parentNode.removeChild(panel);
            }
        }

        return {
            panel: panel,
            toggleBtn: toggleBtn,
            bodyEl: bodyEl,
            adoptAllBtn: adoptAllBtn,
            staleBanner: staleBanner,
            tagsList: tagsList,
            relatedList: relatedList,
            noticesBox: noticesBox,
            store: store,
            expand: function () { setExpanded(true, false); },
            collapse: function (restoreFocus) { setExpanded(false, Boolean(restoreFocus)); },
            fetchSuggestions: fetchSuggestions,
            adoptTag: adoptTag,
            adoptAllTags: adoptAllTags,
            handleFormMutation: handleFormMutation,
            destroy: destroy
        };
    }

    var exportedApi = {
        MAX_SEGMENTS: MAX_SEGMENTS,
        MAX_SEGMENT_CHARS: MAX_SEGMENT_CHARS,
        MAX_TOTAL_CHARS: MAX_TOTAL_CHARS,
        ALLOWED_BLOCK_TYPES: ALLOWED_BLOCK_TYPES,
        EXCLUDED_BLOCK_TYPES: EXCLUDED_BLOCK_TYPES,
        EXCLUDED_SUBFIELD_KEYS: EXCLUDED_SUBFIELD_KEYS,
        parseEditorContext: parseEditorContext,
        extractSnapshotFromDocument: extractSnapshotFromDocument,
        computeSnapshotSignature: computeSnapshotSignature,
        isSafeRelativeUrl: isSafeRelativeUrl,
        mergeTagValue: mergeTagValue,
        readTagsFromInput: readTagsFromInput,
        applyTagsToInput: applyTagsToInput,
        createSuggestionStore: createSuggestionStore,
        mountContentSuggestions: mountContentSuggestions
    };

    if (typeof module !== "undefined" && module.exports) {
        module.exports = exportedApi;
    } else if (typeof document !== "undefined" && document) {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", function () {
                mountContentSuggestions();
            });
        } else {
            mountContentSuggestions();
        }
    }
})(typeof window !== "undefined" ? window : globalThis);
