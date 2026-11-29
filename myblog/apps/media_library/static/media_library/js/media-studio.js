/**
 * Wagtail 后台「音视频中心（Media Studio）」三栏可折叠可拖拽统一工作台控制器。
 *
 * 安全与工程红线：
 * 1. 全程禁止 innerHTML 写入服务端或用户数据，一律使用 textContent / createElement；
 * 2. 切换预览条目时先 pause() 并移除旧 src 防止后台漏音；
 * 3. 三栏宽度与展开状态通过 localStorage 记忆，拖拽边界锁定防塌陷；
 * 4. 统一上传抽屉按扩展名与文件体积自动分流：小文件走 direct-upload，大文件走 RustFS 8 MiB 分片断点续传。
 */

(function (window, document) {
    "use strict";

    var LS_LEFT_W = "ml_studio_left_w";
    var LS_RIGHT_W = "ml_studio_right_w";
    var LS_LEFT_OPEN = "ml_studio_left_open";
    var LS_RIGHT_OPEN = "ml_studio_right_open";
    var LS_VIEW_MODE = "ml_studio_view_mode";
    var LS_SESSION_PREFIX = "ml_upload_session_v1:";
    var SAMPLE_BYTES = 64 * 1024;
    var RETRY_DELAYS_MS = [1000, 2000, 4000];

    var cfgEl = document.getElementById("ml-studio-config");
    var rootEl = document.getElementById("ml-studio-root");
    if (!cfgEl || !rootEl) return;

    var config = {};
    try {
        config = JSON.parse(cfgEl.textContent || "{}");
    } catch (_err) {
        return;
    }
    var urls = config.urls || {};

    var state = {
        tab: config.initial_tab || "all",
        viewMode: localStorage.getItem(LS_VIEW_MODE) === "table" ? "table" : "grid",
        sort: "newest",
        search: "",
        visibility: "all",
        page: 1,
        totalPages: 1,
        totalCount: 0,
        items: [],
        selectedKey: null,
        leftOpen: localStorage.getItem(LS_LEFT_OPEN) !== "0",
        rightOpen: localStorage.getItem(LS_RIGHT_OPEN) !== "0",
        pendingDeleteKey: null,
        subUploadOpen: false
    };

    var uploadState = {
        file: null,
        mediaType: "",
        routeMode: "", // "multipart" | "direct"
        fingerprint: "",
        sessionId: "",
        partSize: Number(config.part_size_bytes || 8 * 1024 * 1024),
        totalParts: 0,
        uploadedParts: {},
        running: false,
        paused: false,
        abortController: null
    };

    var toastTimer = null;
    var searchTimer = null;

    function $(id) {
        return document.getElementById(id);
    }

    function getCsrfToken() {
        var input = document.querySelector('.ml-csrf-holder input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        var cookies = document.cookie ? document.cookie.split(";") : [];
        for (var i = 0; i < cookies.length; i++) {
            var pair = cookies[i].trim();
            if (pair.indexOf("csrftoken=") === 0) {
                return decodeURIComponent(pair.slice("csrftoken=".length));
            }
        }
        return "";
    }

    function formatBytes(num) {
        var v = Math.max(0, Number(num) || 0);
        var gib = 1024 * 1024 * 1024;
        var mib = 1024 * 1024;
        var kib = 1024;
        if (v >= gib) return (v / gib).toFixed(2) + " GiB";
        if (v >= mib) return (v / mib).toFixed(1) + " MiB";
        if (v >= kib) return (v / kib).toFixed(1) + " KiB";
        return v + " B";
    }

    function showToast(msg) {
        var el = $("ml-toast");
        if (!el) return;
        el.textContent = msg;
        el.classList.add("is-show");
        window.clearTimeout(toastTimer);
        toastTimer = window.setTimeout(function () {
            el.classList.remove("is-show");
        }, 2800);
    }

    function itemKey(item) {
        return item ? item.kind + ":" + item.id : null;
    }

    function getSelectedItem() {
        if (!state.selectedKey) return null;
        for (var i = 0; i < state.items.length; i++) {
            if (itemKey(state.items[i]) === state.selectedKey) return state.items[i];
        }
        return null;
    }

    function resolveTemplateUrl(tpl, kind, pk, tid) {
        var out = String(tpl || "")
            .replace("__KIND__", encodeURIComponent(String(kind || "")))
            .replace("__PK__", encodeURIComponent(String(pk || "")));
        if (tid !== undefined && tid !== null) {
            out = out.replace("__TID__", encodeURIComponent(String(tid)));
        }
        return out;
    }

    function isSafeSameOriginUrl(url) {
        return typeof url === "string" && url.length > 0 && url.charAt(0) === "/" && url.charAt(1) !== "/";
    }

    function apiJson(url, options) {
        var opts = options || {};
        var method = (opts.method || "GET").toUpperCase();
        var headers = Object.assign({ Accept: "application/json" }, opts.headers || {});
        if (method !== "GET" && method !== "HEAD") {
            headers["X-CSRFToken"] = getCsrfToken();
        }
        return window.fetch(url, {
            method: method,
            credentials: "same-origin",
            headers: headers,
            body: opts.body,
            signal: opts.signal
        }).then(function (resp) {
            return resp.json().catch(function () {
                return { ok: false, error: "服务端返回无效响应（HTTP " + resp.status + "）。" };
            }).then(function (data) {
                return { status: resp.status, ok: resp.ok && !!(data && data.ok), data: data || {} };
            });
        });
    }

    function makeSvgIcon(pathD, size) {
        var s = String(size || 14);
        var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("class", "ml-icon");
        svg.setAttribute("width", s);
        svg.setAttribute("height", s);
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "2");
        svg.setAttribute("aria-hidden", "true");
        var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", pathD);
        svg.appendChild(path);
        return svg;
    }

    function makeIconButton(title, svgPath, onClick) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ml-icon-action";
        btn.title = title;
        btn.setAttribute("aria-label", title);
        btn.appendChild(makeSvgIcon(svgPath, 14));
        btn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            onClick();
        });
        return btn;
    }

    /* ======================================================================
       一、三栏折叠与可拖拽分隔条（Windows 资源管理器风格）
       ====================================================================== */
    function applyPaneState() {
        var leftPane = $("ml-left-pane");
        var rightPane = $("ml-right-pane");
        var splitL = $("ml-splitter-left");
        var splitR = $("ml-splitter-right");
        var btnL = $("ml-btn-toggle-left");
        var btnR = $("ml-btn-toggle-details");

        if (leftPane) leftPane.classList.toggle("is-collapsed", !state.leftOpen);
        if (splitL) splitL.classList.toggle("is-hidden", !state.leftOpen);
        if (btnL) {
            btnL.classList.toggle("is-on", state.leftOpen);
            btnL.setAttribute("aria-pressed", String(state.leftOpen));
        }

        if (rightPane) rightPane.classList.toggle("is-collapsed", !state.rightOpen);
        if (splitR) splitR.classList.toggle("is-hidden", !state.rightOpen);
        if (btnR) {
            btnR.classList.toggle("is-on", state.rightOpen);
            btnR.setAttribute("aria-pressed", String(state.rightOpen));
        }

        localStorage.setItem(LS_LEFT_OPEN, state.leftOpen ? "1" : "0");
        localStorage.setItem(LS_RIGHT_OPEN, state.rightOpen ? "1" : "0");
    }

    function setColumnWidth(cssVar, lsKey, px, minPx, maxPx) {
        var clamped = Math.max(minPx, Math.min(maxPx, Math.round(px)));
        rootEl.style.setProperty(cssVar, clamped + "px");
        localStorage.setItem(lsKey, String(clamped));
    }

    function restoreColumnWidths() {
        var lw = parseInt(localStorage.getItem(LS_LEFT_W) || "", 10);
        var rw = parseInt(localStorage.getItem(LS_RIGHT_W) || "", 10);
        if (lw >= 160 && lw <= 320) rootEl.style.setProperty("--ml-left-w", lw + "px");
        if (rw >= 290 && rw <= 540) rootEl.style.setProperty("--ml-right-w", rw + "px");
    }

    function bindSplitter(splitterId, side) {
        var el = $(splitterId);
        if (!el) return;
        var minPx = side === "left" ? 160 : 290;
        var maxPx = side === "left" ? 320 : 540;
        var defPx = side === "left" ? 212 : 368;
        var cssVar = side === "left" ? "--ml-left-w" : "--ml-right-w";
        var lsKey = side === "left" ? LS_LEFT_W : LS_RIGHT_W;

        el.addEventListener("dblclick", function () {
            setColumnWidth(cssVar, lsKey, defPx, minPx, maxPx);
            showToast("已恢复该栏默认宽度");
        });

        el.addEventListener("keydown", function (ev) {
            if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
            ev.preventDefault();
            var pane = $(side === "left" ? "ml-left-pane" : "ml-right-pane");
            if (!pane) return;
            var cur = pane.getBoundingClientRect().width;
            var step = ev.key === "ArrowRight" ? 16 : -16;
            setColumnWidth(cssVar, lsKey, side === "left" ? cur + step : cur - step, minPx, maxPx);
        });

        el.addEventListener("pointerdown", function (ev) {
            ev.preventDefault();
            el.setPointerCapture(ev.pointerId);
            el.classList.add("is-dragging");
            rootEl.classList.add("is-resizing");
            var startX = ev.clientX;
            var pane = $(side === "left" ? "ml-left-pane" : "ml-right-pane");
            var startW = pane ? pane.getBoundingClientRect().width : defPx;

            function onMove(moveEv) {
                var dx = moveEv.clientX - startX;
                setColumnWidth(cssVar, lsKey, side === "left" ? startW + dx : startW - dx, minPx, maxPx);
            }
            function onUp() {
                el.classList.remove("is-dragging");
                rootEl.classList.remove("is-resizing");
                el.removeEventListener("pointermove", onMove);
                el.removeEventListener("pointerup", onUp);
                el.removeEventListener("pointercancel", onUp);
            }
            el.addEventListener("pointermove", onMove);
            el.addEventListener("pointerup", onUp);
            el.addEventListener("pointercancel", onUp);
        });
    }

    /* ======================================================================
       二、顶部配额条与计数更新
       ====================================================================== */
    function renderQuotaHeader(quota) {
        if (!quota) return;
        var usedEl = $("ml-hdr-used");
        var quotaEl = $("ml-hdr-quota");
        var progEl = $("ml-hdr-progress");
        var pctEl = $("ml-hdr-pct");
        var boxEl = $("ml-hdr-quota-box");
        if (usedEl) usedEl.textContent = quota.total_label || quota.stored_label || "--";
        if (quotaEl) quotaEl.textContent = quota.quota_label || "--";
        var pct = Number(quota.usage_percent || 0);
        if (progEl) progEl.value = Math.min(100, Math.max(0, pct));
        if (pctEl) pctEl.textContent = pct.toFixed(1) + "%";
        if (boxEl) {
            boxEl.classList.toggle("is-warn", !!quota.is_over_warn && !quota.is_over_quota);
            boxEl.classList.toggle("is-danger", !!quota.is_over_quota);
        }
    }

    function renderNavCounts(counts) {
        if (!counts) return;
        var map = {
            "ml-cnt-all": counts.all,
            "ml-cnt-video": counts.video,
            "ml-cnt-audio": counts.audio,
            "ml-cnt-sub": counts.subtitled,
            "ml-cnt-queue": counts.queue
        };
        Object.keys(map).forEach(function (id) {
            var el = $(id);
            if (el && map[id] !== undefined) el.textContent = String(map[id]);
        });
    }

    /* ======================================================================
       三、中栏资产列表（网格 / 表格 + 悬停快捷操作 + 分页）
       ====================================================================== */
    function openDetailsFor(item, focusSectionId) {
        state.selectedKey = itemKey(item);
        state.pendingDeleteKey = null;
        if (!state.rightOpen) {
            state.rightOpen = true;
            applyPaneState();
        }
        renderLibrary();
        renderInspector();
        if (focusSectionId) {
            var target = $(focusSectionId);
            if (target) target.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
    }

    function copyGatewayUrl(item) {
        if (!item || !item.gateway_url) return;
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(item.gateway_url).catch(function () {});
        }
        showToast("已复制受控网关地址：" + item.gateway_url);
    }

    function buildQuickActions(item, containerClass) {
        var wrap = document.createElement("span");
        wrap.className = containerClass;
        wrap.appendChild(makeIconButton("试看 / 试听", "M8 5v14l11-7z", function () {
            openDetailsFor(item, "ml-insp-preview");
        }));
        wrap.appendChild(makeIconButton("管理字幕 / 歌词", "M4 6h16M4 12h16M4 18h10", function () {
            state.subUploadOpen = true;
            openDetailsFor(item, "ml-insp-subtitles");
        }));
        wrap.appendChild(makeIconButton("复制受控网关地址", "M8 8h12v12H8zM4 16V4h12", function () {
            copyGatewayUrl(item);
        }));
        return wrap;
    }

    function renderLibrary() {
        var gridEl = $("ml-grid-container");
        var tableWrap = $("ml-table-container");
        var tbody = $("ml-table-body");
        var emptyEl = $("ml-library-empty");
        var pagEl = $("ml-pagination");
        if (!gridEl || !tableWrap || !tbody) return;

        var items = state.items || [];
        if (!items.length) {
            gridEl.classList.add("ml-hidden");
            tableWrap.classList.add("ml-hidden");
            if (emptyEl) {
                emptyEl.classList.remove("ml-hidden");
                emptyEl.textContent = state.search
                    ? "没有匹配当前筛选条件的音视频，请尝试清空关键词。"
                    : "当前视图暂无音视频资产，点击左上角「上传音视频」开始入库。";
            }
            if (pagEl) pagEl.classList.add("ml-hidden");
            return;
        }
        if (emptyEl) emptyEl.classList.add("ml-hidden");

        if (state.viewMode === "grid") {
            gridEl.classList.remove("ml-hidden");
            tableWrap.classList.add("ml-hidden");
            gridEl.textContent = "";
            items.forEach(function (item) {
                var key = itemKey(item);
                var card = document.createElement("article");
                card.className = "ml-media-card" + (key === state.selectedKey ? " is-selected" : "");
                card.addEventListener("click", function () {
                    state.selectedKey = key;
                    state.pendingDeleteKey = null;
                    renderLibrary();
                    renderInspector();
                });
                card.addEventListener("dblclick", function () { openDetailsFor(item); });

                var thumb = document.createElement("div");
                thumb.className = "ml-card-thumb " + (item.kind === "video" ? "is-video" : "is-audio");
                if (item.poster_url && isSafeSameOriginUrl(item.poster_url)) {
                    var img = document.createElement("img");
                    img.className = "ml-card-thumb-img";
                    img.src = item.poster_url;
                    img.alt = item.title;
                    img.loading = "lazy";
                    thumb.appendChild(img);
                } else {
                    thumb.textContent = item.kind === "video" ? "视频资产" : "音频资产";
                }
                var dur = document.createElement("span");
                dur.className = "ml-thumb-duration ml-tabular";
                dur.textContent = item.duration_label || "—";
                thumb.appendChild(dur);
                thumb.appendChild(buildQuickActions(item, "ml-quick-hover-bar"));

                var body = document.createElement("div");
                body.className = "ml-card-body";
                var title = document.createElement("div");
                title.className = "ml-card-title";
                title.textContent = item.title;

                var meta1 = document.createElement("div");
                meta1.className = "ml-card-meta ml-tabular";
                var leftMeta = document.createElement("span");
                leftMeta.textContent = item.file_size_label + " · " + (item.tracks ? item.tracks.length : 0) + " 轨";
                var rightMeta = document.createElement("span");
                rightMeta.className = "ml-status-text " + (item.visibility === "public" ? "ml-status-public" : "ml-status-restricted");
                rightMeta.textContent = item.visibility === "public" ? "公开" : "受限";
                meta1.appendChild(leftMeta);
                meta1.appendChild(rightMeta);

                var meta2 = document.createElement("div");
                meta2.className = "ml-card-meta ml-tabular";
                meta2.textContent = item.author + " · 引用 " + item.ref_count + " 篇";

                body.appendChild(title);
                body.appendChild(meta1);
                body.appendChild(meta2);
                card.appendChild(thumb);
                card.appendChild(body);
                gridEl.appendChild(card);
            });
        } else {
            gridEl.classList.add("ml-hidden");
            tableWrap.classList.remove("ml-hidden");
            tbody.textContent = "";
            items.forEach(function (item) {
                var key = itemKey(item);
                var tr = document.createElement("tr");
                if (key === state.selectedKey) tr.className = "is-selected";
                tr.addEventListener("click", function () {
                    state.selectedKey = key;
                    state.pendingDeleteKey = null;
                    renderLibrary();
                    renderInspector();
                });
                tr.addEventListener("dblclick", function () { openDetailsFor(item); });

                var tdTitle = document.createElement("td");
                tdTitle.className = "ml-table-title-cell";
                tdTitle.textContent = item.title;
                tr.appendChild(tdTitle);

                var tdAct = document.createElement("td");
                tdAct.appendChild(buildQuickActions(item, "ml-row-hover-actions"));
                tr.appendChild(tdAct);

                [
                    item.kind === "video" ? "视频" : "音频",
                    item.file_size_label + " / " + (item.duration_label || "—"),
                    (item.tracks ? item.tracks.length : 0) + " 条轨",
                    item.ref_count + " 篇",
                    item.visibility === "public" ? "公开" : "受限"
                ].forEach(function (val, idx) {
                    var td = document.createElement("td");
                    if (idx >= 1 && idx <= 3) td.className = "ml-tabular";
                    if (idx === 4) {
                        td.className = "ml-status-text " + (item.visibility === "public" ? "ml-status-public" : "ml-status-restricted");
                    }
                    td.textContent = val;
                    tr.appendChild(td);
                });
                tbody.appendChild(tr);
            });
        }

        if (pagEl) {
            pagEl.textContent = "";
            if (state.totalPages > 1) {
                pagEl.classList.remove("ml-hidden");
                var prevBtn = document.createElement("button");
                prevBtn.type = "button";
                prevBtn.className = "ml-btn ml-btn-sm";
                prevBtn.textContent = "上一页";
                prevBtn.disabled = state.page <= 1;
                prevBtn.addEventListener("click", function () {
                    state.page = Math.max(1, state.page - 1);
                    loadItems();
                });
                var info = document.createElement("span");
                info.className = "ml-ws-sub ml-tabular";
                info.textContent = "第 " + state.page + " / " + state.totalPages + " 页（共 " + state.totalCount + " 条）";
                var nextBtn = document.createElement("button");
                nextBtn.type = "button";
                nextBtn.className = "ml-btn ml-btn-sm";
                nextBtn.textContent = "下一页";
                nextBtn.disabled = state.page >= state.totalPages;
                nextBtn.addEventListener("click", function () {
                    state.page = Math.min(state.totalPages, state.page + 1);
                    loadItems();
                });
                pagEl.appendChild(prevBtn);
                pagEl.appendChild(info);
                pagEl.appendChild(nextBtn);
            } else {
                pagEl.classList.add("ml-hidden");
            }
        }
    }

    function loadItems(preferredKey) {
        var errBox = $("ml-library-error");
        if (errBox) errBox.classList.add("ml-hidden");
        var qs = new URLSearchParams({
            tab: state.tab === "queue" || state.tab === "settings" ? "all" : state.tab,
            q: state.search,
            visibility: state.visibility,
            sort: state.sort,
            page: String(state.page)
        });
        return apiJson(urls.items + "?" + qs.toString()).then(function (res) {
            if (!res.ok) {
                if (errBox) {
                    errBox.textContent = res.data.error || "加载媒体列表失败。";
                    errBox.classList.remove("ml-hidden");
                }
                return;
            }
            state.items = res.data.items || [];
            state.page = res.data.page || 1;
            state.totalPages = res.data.total_pages || 1;
            state.totalCount = res.data.total_count || 0;
            renderNavCounts(res.data.counts);
            renderQuotaHeader(res.data.quota);

            if (preferredKey) {
                state.selectedKey = preferredKey;
            } else if (!getSelectedItem()) {
                state.selectedKey = state.items.length ? itemKey(state.items[0]) : null;
            }
            renderLibrary();
            renderInspector();
        }).catch(function () {
            if (errBox) {
                errBox.textContent = "网络异常，无法加载媒体列表。";
                errBox.classList.remove("ml-hidden");
            }
        });
    }

    /* ======================================================================
       四、右侧详细信息检查器（实播 + 元数据编辑 + 字幕管理 + 引用与安全删除）
       ====================================================================== */
    function stopInspectorMedia() {
        var dock = $("ml-right-pane");
        if (!dock) return;
        dock.querySelectorAll("video, audio").forEach(function (m) {
            try { m.pause(); } catch (_e) {}
            m.removeAttribute("src");
            try { m.load(); } catch (_e2) {}
        });
    }

    function renderInspector() {
        var dock = $("ml-right-pane");
        if (!dock) return;
        stopInspectorMedia();
        dock.textContent = "";

        var item = getSelectedItem();
        if (!item) {
            var empty = document.createElement("p");
            empty.className = "ml-ws-sub";
            empty.textContent = "在中间列表点选或双击任意音视频条目，即可在此试播、修改信息、上传字幕或安全删除。";
            dock.appendChild(empty);
            return;
        }

        // 顶部标题与隐藏按钮
        var head = document.createElement("div");
        head.className = "ml-inspector-head";
        var h2 = document.createElement("h2");
        h2.textContent = item.kind === "video" ? "视频详细信息" : "音频详细信息";
        var hideBtn = document.createElement("button");
        hideBtn.type = "button";
        hideBtn.className = "ml-btn ml-btn-ghost ml-btn-sm";
        hideBtn.textContent = "隐藏";
        hideBtn.addEventListener("click", function () {
            state.rightOpen = false;
            applyPaneState();
        });
        head.appendChild(h2);
        head.appendChild(hideBtn);
        dock.appendChild(head);

        // 1. 真实受控网关播放器预览
        var stage = document.createElement("div");
        stage.id = "ml-insp-preview";
        stage.className = "ml-preview-stage";
        if (isSafeSameOriginUrl(item.gateway_url)) {
            var mediaEl = document.createElement(item.kind === "video" ? "video" : "audio");
            mediaEl.className = item.kind === "video" ? "ml-player-video" : "ml-player-audio";
            mediaEl.controls = true;
            mediaEl.preload = "metadata";
            if (item.kind === "video") {
                mediaEl.setAttribute("playsinline", "");
                if (item.poster_url && isSafeSameOriginUrl(item.poster_url)) {
                    mediaEl.setAttribute("poster", item.poster_url);
                }
            }
            mediaEl.src = item.gateway_url;
            (item.tracks || []).forEach(function (t) {
                if (!isSafeSameOriginUrl(t.src)) return;
                var trackEl = document.createElement("track");
                trackEl.src = t.src;
                trackEl.kind = item.kind === "audio" ? "metadata" : (t.kind || "subtitles");
                if (t.srclang) trackEl.srclang = t.srclang;
                if (t.label) trackEl.label = t.label;
                if (t.is_default && item.kind === "video") trackEl.default = true;
                mediaEl.appendChild(trackEl);
            });
            stage.appendChild(mediaEl);
        }
        var metaLine = document.createElement("div");
        metaLine.className = "ml-preview-meta ml-tabular";
        metaLine.textContent = item.file_name + " · " + item.file_size_label + " · " + (item.duration_label || "—") + " · " + item.created_at;
        stage.appendChild(metaLine);
        dock.appendChild(stage);

        // 2. 元数据编辑表单
        var form = document.createElement("form");
        form.className = "ml-field-stack";
        var rTitle = document.createElement("div");
        rTitle.className = "ml-field-row";
        var lTitle = document.createElement("label");
        lTitle.textContent = "媒体标题";
        var iTitle = document.createElement("input");
        iTitle.type = "text";
        iTitle.className = "ml-input";
        iTitle.maxLength = 255;
        iTitle.value = item.title;
        iTitle.disabled = !item.can_edit;
        rTitle.appendChild(lTitle);
        rTitle.appendChild(iTitle);

        var rDur = document.createElement("div");
        rDur.className = "ml-field-row";
        var lDur = document.createElement("label");
        lDur.textContent = "时长（秒，可选）";
        var iDur = document.createElement("input");
        iDur.type = "number";
        iDur.min = "0";
        iDur.className = "ml-input ml-tabular";
        iDur.value = item.duration !== null && item.duration !== undefined ? String(item.duration) : "";
        iDur.disabled = !item.can_edit;
        rDur.appendChild(lDur);
        rDur.appendChild(iDur);

        var rVis = document.createElement("div");
        rVis.className = "ml-field-row";
        var lVis = document.createElement("label");
        lVis.textContent = "访问控制策略";
        var sVis = document.createElement("select");
        sVis.className = "ml-select";
        sVis.disabled = !item.can_change_visibility;
        [["public", "公开（全站可播）"], ["restricted", "受限（仅作者与主编）"]].forEach(function (pair) {
            var opt = document.createElement("option");
            opt.value = pair[0];
            opt.textContent = pair[1];
            if (pair[0] === item.visibility) opt.selected = true;
            sVis.appendChild(opt);
        });
        rVis.appendChild(lVis);
        rVis.appendChild(sVis);

        var editMsg = document.createElement("div");
        editMsg.className = "ml-hidden";

        var actRow = document.createElement("div");
        actRow.className = "ml-cmd-group";
        if (item.can_edit) {
            var saveBtn = document.createElement("button");
            saveBtn.type = "submit";
            saveBtn.className = "ml-btn ml-btn-primary ml-btn-sm";
            saveBtn.textContent = "保存修改";
            actRow.appendChild(saveBtn);
        }
        if (item.edit_url && isSafeSameOriginUrl(item.edit_url)) {
            var advLink = document.createElement("a");
            advLink.href = item.edit_url;
            advLink.className = "ml-btn ml-btn-sm";
            advLink.textContent = item.kind === "video" ? "高级编辑 / 换封面" : "高级编辑页";
            actRow.appendChild(advLink);
        }

        form.addEventListener("submit", function (ev) {
            ev.preventDefault();
            editMsg.className = "ml-hidden";
            var body = {
                title: iTitle.value.trim(),
                duration: iDur.value.trim() === "" ? null : Number(iDur.value)
            };
            if (item.can_change_visibility) {
                body.visibility = sVis.value;
            }
            var updUrl = resolveTemplateUrl(urls.item_update_tpl, item.kind, item.id);
            apiJson(updUrl, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body)
            }).then(function (res) {
                if (!res.ok) {
                    editMsg.className = "ml-notice ml-notice-danger";
                    editMsg.textContent = res.data.error || "保存失败。";
                    return;
                }
                var updated = res.data.item;
                for (var idx = 0; idx < state.items.length; idx++) {
                    if (itemKey(state.items[idx]) === itemKey(updated)) {
                        state.items[idx] = updated;
                        break;
                    }
                }
                renderLibrary();
                renderInspector();
                showToast("已保存「" + updated.title + "」");
            });
        });

        form.appendChild(rTitle);
        form.appendChild(rDur);
        form.appendChild(rVis);
        form.appendChild(editMsg);
        form.appendChild(actRow);
        dock.appendChild(form);

        // 3. 外挂字幕 / 歌词 / 会议记录管理
        var subBox = document.createElement("div");
        subBox.id = "ml-insp-subtitles";
        subBox.className = "ml-field-stack";
        var subHead = document.createElement("div");
        subHead.className = "ml-card-meta";
        var subTitle = document.createElement("strong");
        subTitle.textContent = "外挂字幕 / 歌词 / 会议记录（" + (item.tracks ? item.tracks.length : 0) + "）";
        subHead.appendChild(subTitle);
        if (item.can_edit) {
            var toggleSubBtn = document.createElement("button");
            toggleSubBtn.type = "button";
            toggleSubBtn.className = "ml-btn ml-btn-sm";
            toggleSubBtn.textContent = state.subUploadOpen ? "收起上传" : "+ 上传字幕/歌词";
            toggleSubBtn.addEventListener("click", function () {
                state.subUploadOpen = !state.subUploadOpen;
                renderInspector();
            });
            subHead.appendChild(toggleSubBtn);
        }
        subBox.appendChild(subHead);

        if (item.can_edit && state.subUploadOpen) {
            var upForm = document.createElement("form");
            upForm.className = "ml-sub-upload-box";
            var fInput = document.createElement("input");
            fInput.type = "file";
            fInput.accept = ".vtt,.srt,.txt,.lrc";
            fInput.className = "ml-file-input";
            fInput.required = true;
            var lblInput = document.createElement("input");
            lblInput.type = "text";
            lblInput.maxLength = 120;
            lblInput.className = "ml-input";
            lblInput.placeholder = "轨名称（留空取文件名，如：会议原文 / 歌词）";
            var langInput = document.createElement("input");
            langInput.type = "text";
            langInput.maxLength = 32;
            langInput.className = "ml-input";
            langInput.value = "zh-CN";
            var defLabel = document.createElement("label");
            defLabel.className = "ml-checkbox-row";
            var defCheck = document.createElement("input");
            defCheck.type = "checkbox";
            defLabel.appendChild(defCheck);
            defLabel.appendChild(document.createTextNode("设为默认轨"));
            var subErr = document.createElement("div");
            subErr.className = "ml-hidden";
            var subSubmit = document.createElement("button");
            subSubmit.type = "submit";
            subSubmit.className = "ml-btn ml-btn-primary ml-btn-sm";
            subSubmit.textContent = "上传并转 WebVTT";

            upForm.addEventListener("submit", function (ev) {
                ev.preventDefault();
                subErr.className = "ml-hidden";
                if (!fInput.files || !fInput.files[0]) {
                    subErr.className = "ml-notice ml-notice-danger";
                    subErr.textContent = "请先选择字幕/歌词文件。";
                    return;
                }
                var fd = new FormData();
                fd.append("subtitle_file", fInput.files[0]);
                fd.append("label", lblInput.value.trim());
                fd.append("language", langInput.value.trim() || "zh-CN");
                fd.append("kind", item.kind === "audio" ? "metadata" : "subtitles");
                if (defCheck.checked) fd.append("is_default", "1");
                subSubmit.disabled = true;
                var upUrl = resolveTemplateUrl(urls.sub_upload_tpl, item.kind, item.id);
                apiJson(upUrl, { method: "POST", body: fd }).then(function (res) {
                    subSubmit.disabled = false;
                    if (!res.ok) {
                        subErr.className = "ml-notice ml-notice-danger";
                        subErr.textContent = res.data.error || "上传失败。";
                        return;
                    }
                    item.tracks = res.data.tracks || [];
                    state.subUploadOpen = false;
                    renderLibrary();
                    renderInspector();
                    showToast("字幕轨已转换入库（共 " + (res.data.cue_count || 0) + " 段）");
                });
            });

            upForm.appendChild(fInput);
            upForm.appendChild(lblInput);
            upForm.appendChild(langInput);
            upForm.appendChild(defLabel);
            upForm.appendChild(subErr);
            upForm.appendChild(subSubmit);
            subBox.appendChild(upForm);
        }

        var subList = document.createElement("div");
        subList.className = "ml-sub-list";
        if (!item.tracks || !item.tracks.length) {
            var noSub = document.createElement("span");
            noSub.className = "ml-ws-sub";
            noSub.textContent = "尚未挂载字幕、歌词或会议文字记录。";
            subList.appendChild(noSub);
        } else {
            item.tracks.forEach(function (t) {
                var row = document.createElement("div");
                row.className = "ml-sub-row";
                var info = document.createElement("span");
                info.className = "ml-sub-info ml-tabular";
                info.textContent = t.label + " · ." + t.source_format + " · " + t.byte_size_label + (t.is_default ? "（默认）" : "");
                var btns = document.createElement("span");
                btns.className = "ml-cmd-group";
                if (isSafeSameOriginUrl(t.src)) {
                    var vttLink = document.createElement("a");
                    vttLink.href = t.src;
                    vttLink.target = "_blank";
                    vttLink.rel = "noopener";
                    vttLink.className = "ml-btn ml-btn-sm";
                    vttLink.textContent = "VTT";
                    btns.appendChild(vttLink);
                }
                if (item.can_edit && !t.is_default) {
                    var defBtn = document.createElement("button");
                    defBtn.type = "button";
                    defBtn.className = "ml-btn ml-btn-sm";
                    defBtn.textContent = "设默认";
                    defBtn.addEventListener("click", function () {
                        var dUrl = resolveTemplateUrl(urls.sub_default_tpl, item.kind, item.id, t.id);
                        apiJson(dUrl, { method: "POST" }).then(function (res) {
                            if (!res.ok) { showToast(res.data.error || "设置默认失败"); return; }
                            item.tracks = res.data.tracks || [];
                            renderInspector();
                            showToast("已将「" + t.label + "」设为默认轨");
                        });
                    });
                    btns.appendChild(defBtn);
                }
                if (item.can_edit) {
                    var delBtn = document.createElement("button");
                    delBtn.type = "button";
                    delBtn.className = "ml-btn ml-btn-danger ml-btn-sm";
                    delBtn.textContent = "移除";
                    delBtn.addEventListener("click", function () {
                        var rUrl = resolveTemplateUrl(urls.sub_delete_tpl, item.kind, item.id, t.id);
                        apiJson(rUrl, { method: "POST" }).then(function (res) {
                            if (!res.ok) { showToast(res.data.error || "移除失败"); return; }
                            item.tracks = res.data.tracks || [];
                            renderLibrary();
                            renderInspector();
                            showToast("已移除字幕轨「" + t.label + "」");
                        });
                    });
                    btns.appendChild(delBtn);
                }
                row.appendChild(info);
                row.appendChild(btns);
                subList.appendChild(row);
            });
        }
        subBox.appendChild(subList);
        dock.appendChild(subBox);

        // 4. 引用文章直达链接与安全删除（MEDIA-REF-01）
        var refBox = document.createElement("div");
        refBox.className = "ml-field-stack";
        var refTitle = document.createElement("strong");
        refTitle.textContent = "引用文章与安全删除（MEDIA-REF-01）";
        refBox.appendChild(refTitle);

        if (item.refs && item.refs.length) {
            item.refs.forEach(function (ref) {
                if (ref.edit_url && isSafeSameOriginUrl(ref.edit_url)) {
                    var link = document.createElement("a");
                    link.href = ref.edit_url;
                    link.className = "ml-ref-link";
                    link.textContent = "→ 去编辑《" + ref.title + "》（ID:" + ref.page_id + (ref.is_live ? " · 已上线" : " · 草稿/历史") + "）";
                    refBox.appendChild(link);
                } else {
                    var span = document.createElement("span");
                    span.className = "ml-ws-sub";
                    span.textContent = "• " + ref.title;
                    refBox.appendChild(span);
                }
            });
        } else {
            var zeroText = document.createElement("span");
            zeroText.className = "ml-ws-sub";
            zeroText.textContent = "当前全站零引用，删除后将立即释放 " + item.file_size_label + " 配额。";
            refBox.appendChild(zeroText);
        }

        var curKey = itemKey(item);
        if (state.pendingDeleteKey === curKey) {
            var cBox = document.createElement("div");
            cBox.className = "ml-confirm-box";
            var cText = document.createElement("span");
            cText.textContent = "确认删除「" + item.title + "」？底层文件仍受受控存储保护，配额将立即释放。";
            var cBtns = document.createElement("div");
            cBtns.className = "ml-cmd-group";
            var yesBtn = document.createElement("button");
            yesBtn.type = "button";
            yesBtn.className = "ml-btn ml-btn-danger ml-btn-sm";
            yesBtn.textContent = "确认删除";
            yesBtn.addEventListener("click", function () {
                var delUrl = resolveTemplateUrl(urls.item_delete_tpl, item.kind, item.id);
                apiJson(delUrl, { method: "POST" }).then(function (res) {
                    state.pendingDeleteKey = null;
                    if (!res.ok) {
                        showToast(res.data.error || "删除失败");
                        renderInspector();
                        return;
                    }
                    renderQuotaHeader(res.data.quota);
                    showToast("已安全删除并释放配额");
                    state.selectedKey = null;
                    loadItems();
                });
            });
            var noBtn = document.createElement("button");
            noBtn.type = "button";
            noBtn.className = "ml-btn ml-btn-sm";
            noBtn.textContent = "取消";
            noBtn.addEventListener("click", function () {
                state.pendingDeleteKey = null;
                renderInspector();
            });
            cBtns.appendChild(yesBtn);
            cBtns.appendChild(noBtn);
            cBox.appendChild(cText);
            cBox.appendChild(cBtns);
            refBox.appendChild(cBox);
        } else {
            var delAssetBtn = document.createElement("button");
            delAssetBtn.type = "button";
            delAssetBtn.className = "ml-btn ml-btn-danger ml-btn-sm";
            if (!item.can_delete) {
                delAssetBtn.textContent = "无删除权限";
                delAssetBtn.disabled = true;
            } else if (item.ref_count > 0) {
                delAssetBtn.textContent = "正被引用（禁止删除）";
                delAssetBtn.disabled = true;
            } else {
                delAssetBtn.textContent = "安全删除该资产";
                delAssetBtn.addEventListener("click", function () {
                    state.pendingDeleteKey = curKey;
                    renderInspector();
                });
            }
            refBox.appendChild(delAssetBtn);
        }
        dock.appendChild(refBox);
    }

    /* ======================================================================
       五、断点续传队列与内嵌配额设置
       ====================================================================== */
    function loadQueue() {
        var listEl = $("ml-queue-list");
        var msgEl = $("ml-queue-msg");
        var cleanBtn = $("ml-btn-queue-cleanup");
        if (!listEl) return;
        if (msgEl) msgEl.classList.add("ml-hidden");
        apiJson(urls.queue).then(function (res) {
            if (!res.ok) {
                listEl.textContent = res.data.error || "加载断点队列失败。";
                return;
            }
            renderQuotaHeader(res.data.quota);
            if (cleanBtn) cleanBtn.classList.toggle("ml-hidden", !res.data.can_cleanup);
            var sessions = res.data.sessions || [];
            var cntEl = $("ml-cnt-queue");
            if (cntEl) cntEl.textContent = String(sessions.length);
            listEl.textContent = "";
            if (!sessions.length) {
                var ok = document.createElement("div");
                ok.className = "ml-notice ml-notice-ok";
                ok.textContent = "当前没有未完成的在途分片任务，无冗余预留配额。";
                listEl.appendChild(ok);
                return;
            }
            sessions.forEach(function (s) {
                var row = document.createElement("div");
                row.className = "ml-sub-row";
                var info = document.createElement("div");
                var strong = document.createElement("strong");
                strong.textContent = s.title + "（" + s.original_name + "）";
                var sub = document.createElement("div");
                sub.className = "ml-ws-sub ml-tabular";
                sub.textContent = s.expected_size_label + " · 已传 " + s.uploaded_count + " / " + s.total_parts + " 片 · " + s.state_label + " · " + s.last_activity_at;
                info.appendChild(strong);
                info.appendChild(sub);

                var btns = document.createElement("div");
                btns.className = "ml-cmd-group";
                if (s.can_abort) {
                    var resumeBtn = document.createElement("button");
                    resumeBtn.type = "button";
                    resumeBtn.className = "ml-btn ml-btn-primary ml-btn-sm";
                    resumeBtn.textContent = "重选文件续传";
                    resumeBtn.addEventListener("click", function () {
                        openUploadDrawer("请重新选择「" + s.original_name + "」，系统将自动匹配指纹并跳过已传 " + s.uploaded_count + " 片。");
                    });
                    var abortBtn = document.createElement("button");
                    abortBtn.type = "button";
                    abortBtn.className = "ml-btn ml-btn-danger ml-btn-sm";
                    abortBtn.textContent = "取消释放配额";
                    abortBtn.addEventListener("click", function () {
                        apiJson(urls.upload_api_base + s.public_id + "/abort/", { method: "POST" }).then(function (r) {
                            if (!r.ok) { showToast(r.data.error || "取消失败"); return; }
                            showToast("已中止残片并释放 " + s.expected_size_label);
                            loadQueue();
                        });
                    });
                    btns.appendChild(resumeBtn);
                    btns.appendChild(abortBtn);
                }
                row.appendChild(info);
                row.appendChild(btns);
                listEl.appendChild(row);
            });
        });
    }

    function loadSettings() {
        apiJson(urls.settings).then(function (res) {
            if (!res.ok) return;
            renderQuotaHeader(res.data.quota);
            var vals = res.data.values || {};
            var hard = res.data.hard_labels || {};
            var canEdit = !!res.data.can_edit;
            $("ml-cfg-video").value = vals.video_max_gib !== undefined ? vals.video_max_gib : 5;
            $("ml-cfg-audio").value = vals.audio_max_mib !== undefined ? vals.audio_max_mib : 500;
            $("ml-cfg-sub").value = vals.subtitle_max_mib !== undefined ? vals.subtitle_max_mib : 10;
            $("ml-cfg-warn").value = vals.av_warn_gib !== undefined ? vals.av_warn_gib : 40;
            $("ml-cfg-quota").value = vals.av_quota_gib !== undefined ? vals.av_quota_gib : 50;

            $("ml-cfg-hard-summary").textContent =
                " 服务端硬上限：视频 " + (hard.video || "10 GiB") + "、音频 " + (hard.audio || "1 GiB") +
                "、字幕 " + (hard.subtitle || "20 MiB") + "、全站 " + (hard.site || "100 GiB") + "。";
            $("ml-cfg-video-help").textContent = "硬上限 " + (hard.video || "10 GiB") + "；调至 5~10 GiB 前请核对 RustFS 数据盘与备份空间。";
            $("ml-cfg-audio-help").textContent = "硬上限 " + (hard.audio || "1 GiB") + "。";
            $("ml-cfg-sub-help").textContent = "硬上限 " + (hard.subtitle || "20 MiB") + "。";
            $("ml-cfg-site-help").textContent = "硬上限 " + (hard.site || "100 GiB") + "；按已入库 + 上传中预留实时校验。";

            ["ml-cfg-video", "ml-cfg-audio", "ml-cfg-sub", "ml-cfg-warn", "ml-cfg-quota", "ml-cfg-submit"].forEach(function (id) {
                var el = $(id);
                if (el) el.disabled = !canEdit;
            });
            var roleBadge = $("ml-cnt-settings-role");
            if (roleBadge) roleBadge.textContent = canEdit ? "可改" : "只读";
        });
    }

    /* ======================================================================
       六、统一智能分流上传抽屉（小文件直传 + RustFS 8 MiB 分片断点续传）
       ====================================================================== */
    function detectMediaTypeByExt(fileName) {
        var lower = String(fileName || "").toLowerCase();
        var dot = lower.lastIndexOf(".");
        if (dot === -1) return "";
        var ext = lower.slice(dot);
        if ((config.allowed_video_exts || []).indexOf(ext) !== -1) return "video";
        if ((config.allowed_audio_exts || []).indexOf(ext) !== -1) return "audio";
        return "";
    }

    function fnv1aHex(bytes) {
        var h1 = 0x811c9dc5;
        var h2 = 0x811c9dc5;
        for (var i = 0; i < bytes.length; i++) {
            h1 ^= bytes[i];
            h1 = Math.imul(h1, 0x01000193);
            h2 ^= bytes[bytes.length - 1 - i];
            h2 = Math.imul(h2, 0x01000193);
        }
        return ("00000000" + (h1 >>> 0).toString(16)).slice(-8) +
            ("00000000" + (h2 >>> 0).toString(16)).slice(-8);
    }

    function computeFastFingerprint(file) {
        var size = file.size;
        var slices = [];
        var headEnd = Math.min(size, SAMPLE_BYTES);
        slices.push(file.slice(0, headEnd).arrayBuffer());
        if (size > SAMPLE_BYTES * 2) {
            var midStart = Math.max(0, Math.floor((size - SAMPLE_BYTES) / 2));
            slices.push(file.slice(midStart, midStart + SAMPLE_BYTES).arrayBuffer());
        }
        if (size > SAMPLE_BYTES) {
            slices.push(file.slice(Math.max(0, size - SAMPLE_BYTES), size).arrayBuffer());
        }
        return Promise.all(slices).then(function (bufs) {
            var sizeBytes = new TextEncoder().encode("size:" + size + ":");
            var totalLen = sizeBytes.length;
            bufs.forEach(function (b) { totalLen += b.byteLength; });
            var merged = new Uint8Array(totalLen);
            merged.set(sizeBytes, 0);
            var offset = sizeBytes.length;
            bufs.forEach(function (b) {
                merged.set(new Uint8Array(b), offset);
                offset += b.byteLength;
            });
            if (window.crypto && window.crypto.subtle && window.crypto.subtle.digest) {
                return window.crypto.subtle.digest("SHA-256", merged).then(function (digest) {
                    var arr = new Uint8Array(digest);
                    var hex = "";
                    for (var i = 0; i < arr.length; i++) {
                        hex += ("0" + arr[i].toString(16)).slice(-2);
                    }
                    return "sha256-" + hex.slice(0, 32);
                }).catch(function () {
                    return "fnv-" + size + "-" + fnv1aHex(merged);
                });
            }
            return "fnv-" + size + "-" + fnv1aHex(merged);
        });
    }

    function setUploadProgress(pct, statusText, detailText) {
        $("ml-up-progress").value = Math.min(100, Math.max(0, pct));
        $("ml-up-pct").textContent = Math.round(pct) + "%";
        $("ml-up-status").textContent = statusText;
        $("ml-up-detail").textContent = detailText || "";
    }

    function resetUploadUi() {
        if (uploadState.abortController) {
            try { uploadState.abortController.abort(); } catch (_e) {}
        }
        uploadState.file = null;
        uploadState.mediaType = "";
        uploadState.routeMode = "";
        uploadState.fingerprint = "";
        uploadState.sessionId = "";
        uploadState.totalParts = 0;
        uploadState.uploadedParts = {};
        uploadState.running = false;
        uploadState.paused = false;
        uploadState.abortController = null;

        $("ml-up-file").value = "";
        $("ml-up-title").value = "";
        $("ml-up-file-summary").classList.add("ml-hidden");
        $("ml-up-fp-row").classList.add("ml-hidden");
        $("ml-up-resume-hint").classList.add("ml-hidden");
        $("ml-up-result").className = "ml-hidden";
        $("ml-btn-up-start").disabled = true;
        $("ml-btn-up-pause").disabled = true;
        $("ml-btn-up-cancel").disabled = true;
        setUploadProgress(0, "等待选择文件", "");
    }

    function openUploadDrawer(resumeBannerText) {
        var drawer = $("ml-upload-drawer");
        if (!drawer) return;
        var banner = $("ml-up-resume-banner");
        if (banner) {
            if (resumeBannerText) {
                banner.textContent = resumeBannerText;
                banner.classList.remove("ml-hidden");
            } else {
                banner.classList.add("ml-hidden");
            }
        }
        drawer.classList.add("is-open");
        drawer.setAttribute("aria-hidden", "false");
    }

    function closeUploadDrawer() {
        var drawer = $("ml-upload-drawer");
        if (!drawer) return;
        drawer.classList.remove("is-open");
        drawer.setAttribute("aria-hidden", "true");
    }

    function handleFilePicked(file) {
        if (!file) return;
        var mtype = detectMediaTypeByExt(file.name);
        var permWarn = $("ml-up-perm-warn");
        permWarn.classList.add("ml-hidden");
        $("ml-up-result").className = "ml-hidden";

        if (!mtype) {
            permWarn.textContent = "不支持的文件格式，请选择合法的视频或音频文件。";
            permWarn.classList.remove("ml-hidden");
            $("ml-btn-up-start").disabled = true;
            return;
        }
        if ((mtype === "video" && !config.can_upload_video) || (mtype === "audio" && !config.can_upload_audio)) {
            permWarn.textContent = "当前账号无权上传该类型媒体文件。";
            permWarn.classList.remove("ml-hidden");
            $("ml-btn-up-start").disabled = true;
            return;
        }

        uploadState.file = file;
        uploadState.mediaType = mtype;
        uploadState.sessionId = "";
        uploadState.uploadedParts = {};
        uploadState.paused = false;
        uploadState.partSize = Number(config.part_size_bytes || 8 * 1024 * 1024);
        uploadState.routeMode = (config.rustfs_enabled && file.size > uploadState.partSize) ? "multipart" : "direct";

        if (!$("ml-up-title").value.trim()) {
            $("ml-up-title").value = file.name.replace(/\.[^.]+$/, "").slice(0, 255);
        }
        $("ml-up-file-name").textContent = file.name;
        $("ml-up-file-meta").textContent = (mtype === "video" ? "视频" : "音频") + " · " + formatBytes(file.size);
        $("ml-up-route-label").textContent = uploadState.routeMode === "multipart"
            ? "RustFS 8 MiB 分片断点续传（约 " + Math.ceil(file.size / uploadState.partSize) + " 片）"
            : "小文件快速直传通道";
        $("ml-up-file-summary").classList.remove("ml-hidden");
        $("ml-btn-up-start").disabled = false;
        $("ml-btn-up-pause").disabled = true;
        $("ml-btn-up-cancel").disabled = true;
        setUploadProgress(0, "已就绪，点击「开始 / 继续上传」", "");

        if (uploadState.routeMode === "multipart") {
            computeFastFingerprint(file).then(function (fp) {
                if (uploadState.file !== file) return;
                uploadState.fingerprint = fp;
                $("ml-up-fp-value").textContent = fp;
                $("ml-up-fp-row").classList.remove("ml-hidden");
                var savedSid = localStorage.getItem(LS_SESSION_PREFIX + mtype + ":" + fp);
                if (!savedSid) return;
                apiJson(urls.upload_api_base + savedSid + "/status/").then(function (stRes) {
                    if (!stRes.ok || uploadState.file !== file) return;
                    var d = stRes.data;
                    if (d.state === "uploading" && d.expected_size === file.size && d.media_type === mtype) {
                        uploadState.sessionId = savedSid;
                        uploadState.partSize = d.part_size || uploadState.partSize;
                        uploadState.totalParts = d.total_parts || Math.ceil(file.size / uploadState.partSize);
                        uploadState.uploadedParts = {};
                        (d.uploaded_parts || []).forEach(function (n) { uploadState.uploadedParts[n] = true; });
                        var done = Object.keys(uploadState.uploadedParts).length;
                        var hint = $("ml-up-resume-hint");
                        hint.textContent = "发现未完成断点：已传 " + done + " / " + uploadState.totalParts + " 片，点击「开始 / 继续上传」将自动跳过已传分片。";
                        hint.classList.remove("ml-hidden");
                        setUploadProgress((done / uploadState.totalParts) * 100, "已命中历史断点，可继续续传", done + " / " + uploadState.totalParts + " 片");
                        $("ml-btn-up-cancel").disabled = false;
                    }
                });
            });
        }
    }

    function runDirectUpload() {
        var file = uploadState.file;
        var fd = new FormData();
        fd.append("media_type", uploadState.mediaType);
        fd.append("title", $("ml-up-title").value.trim() || file.name.replace(/\.[^.]+$/, ""));
        fd.append("file", file);

        uploadState.running = true;
        uploadState.abortController = new AbortController();
        $("ml-btn-up-start").disabled = true;
        $("ml-btn-up-cancel").disabled = false;
        setUploadProgress(35, "正在通过小文件通道直传...", formatBytes(file.size));

        apiJson(urls.direct_upload, {
            method: "POST",
            body: fd,
            signal: uploadState.abortController.signal
        }).then(function (res) {
            uploadState.running = false;
            $("ml-btn-up-start").disabled = false;
            $("ml-btn-up-cancel").disabled = true;
            var box = $("ml-up-result");
            if (!res.ok) {
                box.className = "ml-notice ml-notice-danger";
                box.textContent = res.data.error || "直传失败。";
                setUploadProgress(0, "上传失败", "");
                return;
            }
            setUploadProgress(100, "入库完成（默认受限）", formatBytes(file.size));
            box.className = "ml-notice ml-notice-ok";
            box.textContent = "入库成功！已在右侧详细信息面板自动选中，可直接挂载字幕或歌词。";
            var newItem = res.data.item;
            showToast("新资产「" + newItem.title + "」已入库");
            loadItems(itemKey(newItem));
        }).catch(function (err) {
            uploadState.running = false;
            $("ml-btn-up-start").disabled = false;
            $("ml-btn-up-cancel").disabled = true;
            if (err && err.name === "AbortError") {
                setUploadProgress(0, "已取消本次直传", "");
            } else {
                setUploadProgress(0, "网络异常，直传失败", "");
            }
        });
    }

    function putPartWithRetry(sessionId, partNum, blob, attempt) {
        var url = urls.upload_api_base + sessionId + "/part/" + partNum + "/";
        return apiJson(url, {
            method: "PUT",
            headers: { "Content-Type": "application/octet-stream" },
            body: blob,
            signal: uploadState.abortController ? uploadState.abortController.signal : undefined
        }).then(function (res) {
            if (res.ok) return res;
            var retryable = res.status === 429 || res.status >= 500;
            if (retryable && attempt < RETRY_DELAYS_MS.length && !uploadState.paused) {
                return new Promise(function (resolve) {
                    window.setTimeout(resolve, RETRY_DELAYS_MS[attempt]);
                }).then(function () {
                    return putPartWithRetry(sessionId, partNum, blob, attempt + 1);
                });
            }
            return res;
        }).catch(function (err) {
            if (err && err.name === "AbortError") throw err;
            if (attempt < RETRY_DELAYS_MS.length && !uploadState.paused) {
                return new Promise(function (resolve) {
                    window.setTimeout(resolve, RETRY_DELAYS_MS[attempt]);
                }).then(function () {
                    return putPartWithRetry(sessionId, partNum, blob, attempt + 1);
                });
            }
            throw err;
        });
    }

    function runMultipartUpload() {
        var file = uploadState.file;
        uploadState.running = true;
        uploadState.paused = false;
        uploadState.abortController = new AbortController();
        $("ml-btn-up-start").disabled = true;
        $("ml-btn-up-pause").disabled = false;
        $("ml-btn-up-cancel").disabled = false;
        $("ml-up-result").className = "ml-hidden";

        var ensureFp = uploadState.fingerprint
            ? Promise.resolve(uploadState.fingerprint)
            : computeFastFingerprint(file).then(function (fp) {
                uploadState.fingerprint = fp;
                return fp;
            });

        ensureFp.then(function (fp) {
            if (uploadState.sessionId) {
                return { ok: true, reused: true };
            }
            var idem = "studio-" + fp + "-" + Date.now();
            return apiJson(urls.upload_init, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    media_type: uploadState.mediaType,
                    title: $("ml-up-title").value.trim() || file.name.replace(/\.[^.]+$/, ""),
                    original_name: file.name,
                    expected_size: file.size,
                    fingerprint: fp,
                    idempotency_key: idem
                })
            }).then(function (res) {
                if (!res.ok) throw new Error(res.data.error || "初始化分片会话失败。");
                uploadState.sessionId = res.data.session_id;
                uploadState.partSize = res.data.part_size || uploadState.partSize;
                uploadState.totalParts = res.data.total_parts || Math.ceil(file.size / uploadState.partSize);
                uploadState.uploadedParts = {};
                (res.data.uploaded_parts || []).forEach(function (n) { uploadState.uploadedParts[n] = true; });
                localStorage.setItem(LS_SESSION_PREFIX + uploadState.mediaType + ":" + fp, uploadState.sessionId);
                return res;
            });
        }).then(function () {
            var totalParts = uploadState.totalParts || Math.ceil(file.size / uploadState.partSize);
            uploadState.totalParts = totalParts;

            function nextPart(n) {
                if (uploadState.paused) return Promise.resolve("paused");
                if (n > totalParts) return Promise.resolve("done");
                if (uploadState.uploadedParts[n]) return nextPart(n + 1);

                var start = (n - 1) * uploadState.partSize;
                var end = Math.min(file.size, start + uploadState.partSize);
                var doneBefore = Object.keys(uploadState.uploadedParts).length;
                setUploadProgress(
                    (doneBefore / totalParts) * 100,
                    "正在上传分片 #" + n + " / " + totalParts + "...",
                    formatBytes(doneBefore * uploadState.partSize) + " / " + formatBytes(file.size)
                );
                return putPartWithRetry(uploadState.sessionId, n, file.slice(start, end), 0).then(function (res) {
                    if (!res.ok) throw new Error(res.data.error || "分片 #" + n + " 上传失败。");
                    uploadState.uploadedParts[n] = true;
                    var doneNow = Object.keys(uploadState.uploadedParts).length;
                    setUploadProgress(
                        (doneNow / totalParts) * 100,
                        "分片 #" + n + " 完成",
                        doneNow + " / " + totalParts + " 片"
                    );
                    return nextPart(n + 1);
                });
            }

            return nextPart(1);
        }).then(function (stepRes) {
            if (stepRes === "paused") {
                uploadState.running = false;
                $("ml-btn-up-start").disabled = false;
                $("ml-btn-up-pause").disabled = true;
                var done = Object.keys(uploadState.uploadedParts).length;
                setUploadProgress((done / uploadState.totalParts) * 100, "已暂停（断点已保留，可随时继续）", done + " / " + uploadState.totalParts + " 片");
                return;
            }
            setUploadProgress(99, "正在合并分片并校验容器签名...", "");
            return apiJson(urls.upload_api_base + uploadState.sessionId + "/complete/", { method: "POST" }).then(function (comp) {
                uploadState.running = false;
                $("ml-btn-up-start").disabled = false;
                $("ml-btn-up-pause").disabled = true;
                $("ml-btn-up-cancel").disabled = true;
                var box = $("ml-up-result");
                if (!comp.ok) {
                    box.className = "ml-notice ml-notice-danger";
                    box.textContent = comp.data.error || "合并校验失败。";
                    return;
                }
                localStorage.removeItem(LS_SESSION_PREFIX + uploadState.mediaType + ":" + uploadState.fingerprint);
                uploadState.sessionId = "";
                setUploadProgress(100, "分片合并与入库完成（默认受限）", comp.data.file_size_label || "");
                box.className = comp.data.faststart_hint ? "ml-notice ml-notice-warn" : "ml-notice ml-notice-ok";
                box.textContent = comp.data.faststart_hint
                    ? "入库成功！提示：该 MP4 索引不在文件头部，建议离线执行 ffmpeg -i 输入.mp4 -c copy -movflags +faststart 输出.mp4 提升网页秒开速度。"
                    : "入库成功！已在右侧详细信息面板自动选中，可直接挂载字幕或歌词。";
                showToast("大文件「" + comp.data.title + "」入库成功");
                loadItems(uploadState.mediaType + ":" + comp.data.asset_pk);
            });
        }).catch(function (err) {
            uploadState.running = false;
            $("ml-btn-up-start").disabled = false;
            $("ml-btn-up-pause").disabled = true;
            if (err && err.name === "AbortError") {
                setUploadProgress(
                    uploadState.totalParts ? (Object.keys(uploadState.uploadedParts).length / uploadState.totalParts) * 100 : 0,
                    "已暂停当前分片，可继续续传",
                    ""
                );
                return;
            }
            var box = $("ml-up-result");
            box.className = "ml-notice ml-notice-danger";
            box.textContent = (err && err.message) || "上传发生异常，请重试。";
        });
    }

    /* ======================================================================
       七、视图切换与全局事件绑定
       ====================================================================== */
    function switchTab(tab) {
        state.tab = tab;
        state.page = 1;
        document.querySelectorAll(".ml-nav-btn[data-tab]").forEach(function (btn) {
            btn.classList.toggle("is-active", btn.getAttribute("data-tab") === tab);
        });
        var isQueue = tab === "queue";
        var isSettings = tab === "settings";
        $("ml-pane-library").classList.toggle("ml-hidden", isQueue || isSettings);
        $("ml-pane-queue").classList.toggle("ml-hidden", !isQueue);
        $("ml-pane-settings").classList.toggle("ml-hidden", !isSettings);
        if (isQueue) loadQueue();
        else if (isSettings) loadSettings();
        else loadItems();
    }

    function init() {
        restoreColumnWidths();
        applyPaneState();
        bindSplitter("ml-splitter-left", "left");
        bindSplitter("ml-splitter-right", "right");

        var allExts = (config.allowed_video_exts || []).concat(config.allowed_audio_exts || []);
        $("ml-up-file").setAttribute("accept", allExts.join(","));
        var hintBox = $("ml-up-allowed-hint");
        if (hintBox) {
            hintBox.textContent = "";
            [
                ["支持视频格式：", (config.allowed_video_exts || []).join(" / ")],
                ["支持音频格式：", (config.allowed_audio_exts || []).join(" / ")],
                ["字幕/歌词格式：", ".vtt / .srt / .txt / .lrc（入库后在右侧详细信息挂载）"]
            ].forEach(function (pair) {
                var line = document.createElement("div");
                var b = document.createElement("strong");
                b.textContent = pair[0];
                line.appendChild(b);
                line.appendChild(document.createTextNode(pair[1]));
                hintBox.appendChild(line);
            });
        }
        if (!config.can_upload_video && !config.can_upload_audio) {
            $("ml-btn-open-upload").disabled = true;
        }

        document.querySelectorAll("[data-view-mode]").forEach(function (btn) {
            var mode = btn.getAttribute("data-view-mode");
            btn.classList.toggle("is-active", mode === state.viewMode);
            btn.setAttribute("aria-pressed", String(mode === state.viewMode));
            btn.addEventListener("click", function () {
                state.viewMode = mode;
                localStorage.setItem(LS_VIEW_MODE, mode);
                document.querySelectorAll("[data-view-mode]").forEach(function (b) {
                    var active = b.getAttribute("data-view-mode") === mode;
                    b.classList.toggle("is-active", active);
                    b.setAttribute("aria-pressed", String(active));
                });
                renderLibrary();
            });
        });

        $("ml-btn-toggle-left").addEventListener("click", function () {
            state.leftOpen = !state.leftOpen;
            applyPaneState();
        });
        $("ml-btn-toggle-details").addEventListener("click", function () {
            state.rightOpen = !state.rightOpen;
            applyPaneState();
        });
        $("ml-btn-reset-widths").addEventListener("click", function () {
            setColumnWidth("--ml-left-w", LS_LEFT_W, 212, 160, 320);
            setColumnWidth("--ml-right-w", LS_RIGHT_W, 368, 290, 540);
            state.leftOpen = true;
            state.rightOpen = true;
            applyPaneState();
            showToast("已恢复三栏默认宽度与展开状态");
        });

        document.querySelectorAll(".ml-nav-btn[data-tab]").forEach(function (btn) {
            btn.addEventListener("click", function () { switchTab(btn.getAttribute("data-tab")); });
        });

        $("ml-search-box").addEventListener("input", function (ev) {
            state.search = ev.target.value;
            state.page = 1;
            window.clearTimeout(searchTimer);
            searchTimer = window.setTimeout(function () {
                if (state.tab === "queue" || state.tab === "settings") switchTab("all");
                else loadItems();
            }, 220);
        });
        $("ml-sort-select").addEventListener("change", function (ev) {
            state.sort = ev.target.value;
            state.page = 1;
            loadItems();
        });
        $("ml-vis-filter").addEventListener("change", function (ev) {
            state.visibility = ev.target.value;
            state.page = 1;
            loadItems();
        });

        // 上传抽屉事件
        $("ml-btn-open-upload").addEventListener("click", function () { openUploadDrawer(""); });
        $("ml-btn-close-upload").addEventListener("click", closeUploadDrawer);
        $("ml-upload-drawer").addEventListener("click", function (ev) {
            if (ev.target === $("ml-upload-drawer")) closeUploadDrawer();
        });
        document.addEventListener("keydown", function (ev) {
            if (ev.key === "Escape" && $("ml-upload-drawer").classList.contains("is-open")) {
                closeUploadDrawer();
            }
        });
        $("ml-up-file").addEventListener("change", function (ev) {
            if (ev.target.files && ev.target.files[0]) handleFilePicked(ev.target.files[0]);
        });
        var dz = $("ml-dropzone");
        dz.addEventListener("dragover", function (ev) { ev.preventDefault(); dz.classList.add("is-dragover"); });
        dz.addEventListener("dragleave", function () { dz.classList.remove("is-dragover"); });
        dz.addEventListener("drop", function (ev) {
            ev.preventDefault();
            dz.classList.remove("is-dragover");
            if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0]) {
                handleFilePicked(ev.dataTransfer.files[0]);
            }
        });
        $("ml-btn-up-start").addEventListener("click", function () {
            if (!uploadState.file || uploadState.running) return;
            if (uploadState.routeMode === "multipart") runMultipartUpload();
            else runDirectUpload();
        });
        $("ml-btn-up-pause").addEventListener("click", function () {
            uploadState.paused = true;
            if (uploadState.abortController) {
                try { uploadState.abortController.abort(); } catch (_e) {}
            }
        });
        $("ml-btn-up-cancel").addEventListener("click", function () {
            uploadState.paused = true;
            if (uploadState.abortController) {
                try { uploadState.abortController.abort(); } catch (_e) {}
            }
            if (uploadState.sessionId) {
                var sid = uploadState.sessionId;
                apiJson(urls.upload_api_base + sid + "/abort/", { method: "POST" }).then(function (res) {
                    if (!res.ok) { showToast(res.data.error || "取消失败"); return; }
                    localStorage.removeItem(LS_SESSION_PREFIX + uploadState.mediaType + ":" + uploadState.fingerprint);
                    resetUploadUi();
                    showToast("已取消分片并释放预占配额");
                    loadItems();
                });
            } else {
                resetUploadUi();
            }
        });
        $("ml-btn-up-reset").addEventListener("click", resetUploadUi);

        // 队列操作
        $("ml-btn-queue-refresh").addEventListener("click", loadQueue);
        $("ml-btn-queue-cleanup").addEventListener("click", function () {
            apiJson(urls.queue_cleanup, { method: "POST" }).then(function (res) {
                var msgEl = $("ml-queue-msg");
                if (!res.ok) {
                    msgEl.className = "ml-notice ml-notice-danger";
                    msgEl.textContent = res.data.error || "清理失败。";
                    return;
                }
                msgEl.className = "ml-notice ml-notice-ok";
                msgEl.textContent = res.data.message || "清理完成。";
                loadQueue();
            });
        });

        // 内嵌配额设置提交
        $("ml-settings-form").addEventListener("submit", function (ev) {
            ev.preventDefault();
            var msgEl = $("ml-cfg-msg");
            msgEl.className = "ml-hidden";
            apiJson(urls.settings, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    video_max_gib: $("ml-cfg-video").value,
                    audio_max_mib: $("ml-cfg-audio").value,
                    subtitle_max_mib: $("ml-cfg-sub").value,
                    av_warn_gib: $("ml-cfg-warn").value,
                    av_quota_gib: $("ml-cfg-quota").value
                })
            }).then(function (res) {
                if (!res.ok) {
                    msgEl.className = "ml-notice ml-notice-danger";
                    msgEl.textContent = res.data.error || "保存配额设置失败。";
                    return;
                }
                renderQuotaHeader(res.data.quota);
                msgEl.className = "ml-notice ml-notice-ok";
                msgEl.textContent = "配额设置已保存生效。";
                showToast("配额设置已更新");
            });
        });

        // 初始加载：先拉取一次配额与计数，再按 initial_tab 展示
        loadItems().then(function () {
            if (state.tab === "queue" || state.tab === "settings") {
                switchTab(state.tab);
            }
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})(window, document);
