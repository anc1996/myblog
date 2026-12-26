/**
 * 全站公共图片灯箱放大引擎 (content-images.js)
 * 统一接管正文插图 (.media-image-wrapper / 文章正文图片) 与文章独立图集 (.gallery-card)，
 * 依托共享 CBStageViewer 提供定点滚轮缩放、拖拽平移、长图适宽、1:1 原尺寸、90° 旋转、
 * 暗/浅/棋盘格底色切换、底部多图缩略图条、分辨率信息与键盘/手势导航（不提供显式下载按钮）。
 */

(function (window, document) {
    "use strict";

    // 拖拽放手后的短保护窗，避免指针落在图本体上误开灯箱
    var inlineSuppressLightboxUntil = 0;
    var inlineSuppressFocusUntil = 0;
    var inlineDismissHook = null;

    function nowMs() {
        return window.performance ? window.performance.now() : Date.now();
    }

    function initContentImageLightbox() {
        var galleryCards = Array.from(document.querySelectorAll(".gallery-card"));
        var bodyImages = Array.from(
            document.querySelectorAll(
                ".media-image-wrapper img, .detail-body-section img, .blog-body-section img, .guide-main img, .project-body-section img"
            )
        ).filter(function (img) {
            if (img.closest(".gallery-card")) return false;
            if (img.closest(".cb-mermaid")) return false;
            if (img.classList.contains("author-avatar")) return false;
            return true;
        });

        var allItems = [];
        galleryCards.forEach(function (card) {
            var src = card.getAttribute("data-full-src") || (card.querySelector("img") ? card.querySelector("img").src : "");
            if (!src) return;
            var thumbEl = card.querySelector("img");
            allItems.push({
                src: src,
                thumbSrc: (thumbEl && thumbEl.src) || src,
                caption: card.getAttribute("data-caption") || "",
                trigger: card
            });
        });

        bodyImages.forEach(function (img) {
            var fullSrc = img.getAttribute("data-full-src") || img.src;
            if (!fullSrc) return;
            var wrapper = img.closest("figure");
            var capEl = wrapper ? wrapper.querySelector("figcaption") : null;
            allItems.push({
                src: fullSrc,
                thumbSrc: img.src || fullSrc,
                caption: (capEl ? capEl.textContent : img.alt) || "",
                trigger: img
            });
        });

        if (allItems.length === 0) return;
        if (document.documentElement.dataset.cbImagesBound === "1") return;
        document.documentElement.dataset.cbImagesBound = "1";

        var activeItems = [];
        var currentIdx = 0;
        var rotationDeg = 0;
        var activeViewer = null;
        var activeImg = null;
        var activeWrap = null;
        var thumbButtons = [];

        var ROTATE_LEFT_SVG = '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>';
        var ROTATE_RIGHT_SVG = '<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>';

        function isInsideCollapsedBlockquote(el) {
            return Boolean(el && typeof el.closest === "function" && el.closest(".cb-bq-collapsible.is-collapsed"));
        }

        function effectiveDimensions(imgEl, deg) {
            var nw = imgEl.naturalWidth || imgEl.width || 0;
            var nh = imgEl.naturalHeight || imgEl.height || 0;
            if (!nw || !nh) return { width: 0, height: 0 };
            var normalized = ((deg % 360) + 360) % 360;
            if (normalized === 90 || normalized === 270) {
                return { width: nh, height: nw };
            }
            return { width: nw, height: nh };
        }

        function updateImageMeta(imgEl, item) {
            if (!activeViewer) return;
            var nw = imgEl.naturalWidth || 0;
            var nh = imgEl.naturalHeight || 0;
            var idxText = (currentIdx + 1) + " / " + activeItems.length;
            var resText = (nw > 0 && nh > 0) ? (nw + " × " + nh) : "";
            activeViewer.setTitle(item.caption || "图片预览");
            activeViewer.setMeta(resText ? (idxText + " · " + resText) : idxText);
            activeViewer.setCaption(item.caption || ("第 " + (currentIdx + 1) + " 张，共 " + activeItems.length + " 张"));
        }

        function applyRotation(nextDeg) {
            rotationDeg = ((nextDeg % 360) + 360) % 360;
            if (activeWrap) {
                activeWrap.style.transform = rotationDeg ? ("rotate(" + rotationDeg + "deg)") : "";
            }
            if (activeViewer && activeImg) {
                var dims = effectiveDimensions(activeImg, rotationDeg);
                activeViewer.updateNaturalSize(dims.width, dims.height, "fit");
            }
        }

        function renderCurrentItem(idx) {
            if (!activeViewer || activeItems.length === 0) return;
            if (idx < 0) idx = activeItems.length - 1;
            if (idx >= activeItems.length) idx = 0;
            currentIdx = idx;
            rotationDeg = 0;

            var item = activeItems[currentIdx];
            var wrap = document.createElement("div");
            wrap.className = "cb-stage-img-wrap";
            var img = document.createElement("img");
            img.className = "cb-stage-img";
            img.alt = item.caption || ("图片 " + (currentIdx + 1));
            img.draggable = false;
            wrap.appendChild(img);

            activeWrap = wrap;
            activeImg = img;

            thumbButtons.forEach(function (btn, i) {
                btn.classList.toggle("is-active", i === currentIdx);
                btn.setAttribute("aria-current", i === currentIdx ? "true" : "false");
                if (i === currentIdx && typeof btn.scrollIntoView === "function") {
                    btn.scrollIntoView({ inline: "nearest", block: "nearest" });
                }
            });

            updateImageMeta(img, item);
            activeViewer.setContent(wrap, { width: 0, height: 0 }, "fit");

            img.onload = function () {
                if (activeImg !== img || !activeViewer) return;
                updateImageMeta(img, item);
                var dims = effectiveDimensions(img, rotationDeg);
                // 长图自动识别（高度明显大于宽度的纵向长图），默认走适配宽度顶对齐阅读
                var isTallLongImage = dims.width > 0 && dims.height > dims.width * 1.85;
                activeViewer.updateNaturalSize(dims.width, dims.height, isTallLongImage ? "fit-width" : "fit");
            };
            img.src = item.src;
        }

        function openLightbox(trigger) {
            // 打开灯箱时按当前展开态动态收集画廊，排除仍处于折叠引用块内的图片以防剧透
            if (isInsideCollapsedBlockquote(trigger)) return;
            activeItems = allItems.filter(function (it) {
                return !isInsideCollapsedBlockquote(it.trigger);
            });
            var startIdx = -1;
            for (var k = 0; k < activeItems.length; k++) {
                if (activeItems[k].trigger === trigger) {
                    startIdx = k;
                    break;
                }
            }
            if (startIdx === -1) return;

            if (typeof inlineDismissHook === "function") inlineDismissHook();
            if (!window.CBStageViewer || typeof window.CBStageViewer.open !== "function") {
                // 兜底：公共查看器未就绪时仅新标签打开受控网关地址
                if (activeItems[startIdx] && activeItems[startIdx].src) {
                    window.open(activeItems[startIdx].src, "_blank", "noopener");
                }
                return;
            }

            thumbButtons = [];
            activeViewer = window.CBStageViewer.open({
                title: "图片预览",
                ariaLabel: "图片灯箱查看器",
                minScale: 0.25,
                maxScale: 5.0,
                maxFitScale: 1.0,
                enableFitWidth: true,
                initialBackdrop: "dark",
                showFooter: true,
                hintText: activeItems.length > 1
                    ? "滚轮缩放 · 拖拽平移 · ←/→ 切图 · 双击切换 · Esc 退出"
                    : "滚轮缩放 · 拖拽平移 · 双击切换 · Esc 退出",
                triggerEl: trigger,
                onPrev: activeItems.length > 1 ? function () { renderCurrentItem(currentIdx - 1); } : null,
                onNext: activeItems.length > 1 ? function () { renderCurrentItem(currentIdx + 1); } : null,
                onClose: function () {
                    activeViewer = null;
                    activeImg = null;
                    activeWrap = null;
                    thumbButtons = [];
                    inlineSuppressFocusUntil = nowMs() + 250;
                },
            });

            activeViewer.setNavVisible(activeItems.length > 1);

            // 图片专属控制：90° 左旋 / 右旋（按决策 A 不提供显式下载按钮）
            var btnRotateLeft = window.CBStageViewer.createToolbarButton({
                icon: ROTATE_LEFT_SVG,
                title: "向左旋转 90°",
                ariaLabel: "向左旋转 90 度",
                onClick: function () { applyRotation(rotationDeg - 90); },
            });
            var btnRotateRight = window.CBStageViewer.createToolbarButton({
                icon: ROTATE_RIGHT_SVG,
                title: "向右旋转 90°",
                ariaLabel: "向右旋转 90 度",
                onClick: function () { applyRotation(rotationDeg + 90); },
            });
            activeViewer.extraSlot.appendChild(btnRotateLeft);
            activeViewer.extraSlot.appendChild(btnRotateRight);

            // 多图底部缩略图导览条
            if (activeItems.length >= 2) {
                activeViewer.thumbsEl.hidden = false;
                activeItems.forEach(function (it, i) {
                    var tb = document.createElement("button");
                    tb.type = "button";
                    tb.className = "cb-stage-thumb-btn";
                    tb.title = it.caption || ("第 " + (i + 1) + " 张");
                    tb.setAttribute("aria-label", "切换到第 " + (i + 1) + " 张图片");
                    var tImg = document.createElement("img");
                    tImg.src = it.thumbSrc || it.src;
                    tImg.alt = "";
                    tImg.loading = "lazy";
                    tb.appendChild(tImg);
                    tb.addEventListener("click", function () {
                        renderCurrentItem(i);
                    });
                    activeViewer.thumbsEl.appendChild(tb);
                    thumbButtons.push(tb);
                });
            }

            renderCurrentItem(startIdx);
        }

        allItems.forEach(function (item) {
            var el = item.trigger;
            el.style.cursor = "zoom-in";
            if (el.tagName !== "A") {
                el.tabIndex = 0;
                el.setAttribute("role", "button");
            }
            el.addEventListener("click", function (e) {
                if (nowMs() < inlineSuppressLightboxUntil) {
                    e.preventDefault();
                    return;
                }
                if (el.closest("a")) e.preventDefault();
                openLightbox(el);
            });
            el.addEventListener("keydown", function (e) {
                if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    openLightbox(el);
                }
            });
        });
    }

    /**
     * 博客详情正文独立 figure.cb-image 按需等比居中缩放（当前页内存态，全页仅复用 1 套控件）
     * 桌面：悬停或键盘聚焦图片弹出；移动端/触屏：视口内惰性挂载原生「调整尺寸」按钮触发，不干扰点图开灯箱。
     */
    function initBlogInlineImageResize() {
        if (document.documentElement.dataset.cbInlineResizeBound === "1") return;
        var sections = Array.from(document.querySelectorAll('[itemtype$="/BlogPosting"] .detail-body-section'));
        if (sections.length === 0) return;
        document.documentElement.dataset.cbInlineResizeBound = "1";

        var EXCLUDED_ANCESTOR =
            "a, table, .responsive-table-wrapper, .custom-table-container, .cb-media-text, .cb-mermaid, " +
            ".gallery-card, .blog-gallery-section, .tutorial-step-card, .tutorial-lead-card, " +
            ".callout-card, .faq-card, .reference-link-card, .media-document-card, .media-embed-wrapper";
        var EXCLUDED_FIG_SELECTOR =
            ".cb-image--left, .cb-image--right, .cb-image--full, .format-left, .format-right, .format-full, .cb-img-w-100";
        var BUCKETS = { "cb-img-w-25": "25%", "cb-img-w-33": "33%", "cb-img-w-50": "50%", "cb-img-w-67": "67%", "cb-img-w-75": "75%" };

        var stateMap = new WeakMap();
        var ui = null;
        var active = null; // { fig, img }
        var pinned = false;
        var hideTimer = null;
        var drag = null;
        var touchMq = window.matchMedia ? window.matchMedia("(hover: none), (pointer: coarse), (max-width: 768px)") : null;
        var triggerIo = null;

        function clamp(val, min, max) {
            return Math.max(min, Math.min(max, val));
        }

        function getState(fig) {
            var st = stateMap.get(fig);
            if (!st) {
                st = { mode: "default", pct: null, px: null, saved: false, origW: "", origMaxW: "" };
                stateMap.set(fig, st);
            }
            return st;
        }

        function resolveEligibleFigure(node, section) {
            if (!node || !node.closest) return null;
            var fig = node.closest("figure.cb-image");
            if (!fig || !section.contains(fig)) return null;
            if (fig.matches(EXCLUDED_FIG_SELECTOR) || fig.closest(EXCLUDED_ANCESTOR)) return null;
            var imgs = fig.querySelectorAll("img");
            if (imgs.length !== 1) return null;
            var img = imgs[0];
            if (img.parentElement !== fig || img.classList.contains("author-avatar")) return null;
            if (img.matches(EXCLUDED_FIG_SELECTOR)) return null;
            return { fig: fig, img: img };
        }

        function getProseWidth(fig) {
            var parent = fig.parentElement || sections[0];
            var cs = window.getComputedStyle(parent);
            var inner = parent.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
            return Math.max(160, Math.floor(inner || parent.clientWidth || 320));
        }

        function getDefaultLabel(fig, img, st) {
            var keys = Object.keys(BUCKETS);
            for (var i = 0; i < keys.length; i++) {
                if (fig.classList.contains(keys[i])) return "默认 · 原 " + BUCKETS[keys[i]];
            }
            if (st.saved ? (st.origW || st.origMaxW) : (img.style.width || img.style.maxWidth)) {
                return "默认 · 作者尺寸";
            }
            // UX-04 服务端为未指定像素宽高的图片自动注入原图 width/height 并标记 cb-img-intrinsic，
            // 不应将其误显示为作者手动指定的像素宽度
            if (img.classList.contains("cb-img-intrinsic")) {
                return "默认尺寸";
            }
            var wAttr = img.getAttribute("width");
            return wAttr ? ("默认 · 原 " + wAttr + "px") : "默认尺寸";
        }

        function makeSvg(pathMarkup) {
            var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
            svg.setAttribute("viewBox", "0 0 24 24");
            svg.setAttribute("fill", "none");
            svg.setAttribute("stroke", "currentColor");
            svg.setAttribute("stroke-width", "1.9");
            svg.setAttribute("stroke-linecap", "round");
            svg.setAttribute("stroke-linejoin", "round");
            svg.setAttribute("aria-hidden", "true");
            svg.setAttribute("class", "cb-inline-resize-icon");
            svg.innerHTML = pathMarkup;
            return svg;
        }

        function applyAndSync(announce, cachedMetrics) {
            if (!active || !ui) return;
            var fig = active.fig;
            var img = active.img;
            var st = getState(fig);
            // Phase 1: 布局读取（尽量复用拖拽启动时缓存的容器宽度，避免每帧 getComputedStyle）
            var proseW = (cachedMetrics && cachedMetrics.proseW) ? cachedMetrics.proseW : getProseWidth(fig);
            var minW = (cachedMetrics && cachedMetrics.minW) ? cachedMetrics.minW : Math.min(220, Math.max(120, Math.round(proseW * 0.45)));
            var edgeInset = (touchMq && touchMq.matches) ? 0 : 12;

            // Phase 2: 写入图片宽度样式
            if (!st.saved) {
                st.origW = img.style.width || "";
                st.origMaxW = img.style.maxWidth || "";
                st.saved = true;
            }

            if (st.mode === "default") {
                fig.removeAttribute("data-cb-inline-resized");
                fig.style.removeProperty("--cb-inline-width");
                img.style.width = st.origW;
                img.style.maxWidth = st.origMaxW;
            } else {
                if (st.origW) img.style.removeProperty("width");
                if (st.origMaxW) img.style.removeProperty("max-width");
                fig.setAttribute("data-cb-inline-resized", "1");
                if (st.mode === "pct") {
                    fig.style.setProperty("--cb-inline-width", st.pct + "%");
                } else {
                    st.px = clamp(Math.round(st.px), minW, proseW);
                    fig.style.setProperty("--cb-inline-width", st.px + "px");
                }
            }

            // Phase 3: 集中一次几何读取，杜绝读写交错强制重排
            var imgRect = img.getBoundingClientRect();
            var renderedW = Math.max(1, Math.round(imgRect.width));
            var imgH = Math.round(imgRect.height);
            var imgW = renderedW;
            var imgL = img.offsetLeft;
            var imgT = img.offsetTop;

            // Phase 4: 集中写入把手定位与状态栏 UI
            var pct = clamp(Math.round((renderedW / proseW) * 100), 1, 100);
            var handleTop = Math.round(imgT + imgH / 2) + "px";
            var handleHeight = Math.round(clamp(imgH * 0.65, Math.min(44, imgH || 44), 96)) + "px";
            var leftPx = Math.round(imgL - edgeInset) + "px";
            var rightPx = Math.round(imgL + imgW - 24 + edgeInset) + "px";

            ui.left.style.left = leftPx;
            ui.right.style.left = rightPx;
            [ui.left, ui.right].forEach(function (h) {
                h.style.top = handleTop;
                h.style.height = handleHeight;
                h.setAttribute("aria-valuemin", String(minW));
                h.setAttribute("aria-valuemax", String(proseW));
                h.setAttribute("aria-valuenow", String(renderedW));
                h.setAttribute("aria-valuetext", renderedW + " 像素，占正文 " + pct + "%");
            });

            ui.defaultOpt.textContent = getDefaultLabel(fig, img, st);
            ui.readout.textContent = renderedW + " px · " + pct + "%";
            ui.btnDown.disabled = renderedW <= minW + 1;
            ui.btnUp.disabled = renderedW >= proseW - 1;
            ui.btnReset.disabled = st.mode === "default";

            if (st.mode === "default") {
                ui.customOpt.hidden = true;
                ui.select.value = "default";
            } else if (st.mode === "pct" && (st.pct === 50 || st.pct === 65 || st.pct === 80 || st.pct === 100)) {
                ui.customOpt.hidden = true;
                ui.select.value = String(st.pct);
            } else {
                ui.customOpt.hidden = false;
                ui.customOpt.textContent = "自定义 · " + renderedW + "px";
                ui.select.value = "custom";
            }

            if (announce) {
                ui.live.textContent = st.mode === "default"
                    ? ("已还原图片尺寸，当前 " + renderedW + " 像素（正文 " + pct + "%）")
                    : ("图片宽度已调整为 " + renderedW + " 像素（正文 " + pct + "%）");
            }
        }

        function setPx(px, announce, cachedMetrics) {
            if (!active) return;
            var st = getState(active.fig);
            st.mode = "px";
            st.px = px;
            st.pct = null;
            applyAndSync(announce, cachedMetrics);
        }

        function setPreset(val, announce) {
            if (!active) return;
            var st = getState(active.fig);
            if (val === "default") {
                st.mode = "default";
                st.px = null;
                st.pct = null;
            } else {
                var n = Number(val);
                if (!Number.isNaN(n) && n > 0) {
                    st.mode = "pct";
                    st.pct = clamp(Math.round(n), 20, 100);
                    st.px = null;
                }
            }
            applyAndSync(announce);
        }

        function stepSize(dir) {
            if (!active) return;
            var proseW = getProseWidth(active.fig);
            var curW = Math.round(active.img.getBoundingClientRect().width);
            setPx(curW + dir * (proseW <= 420 ? 32 : 40), true);
        }

        function clearHideTimer() {
            if (hideTimer) {
                window.clearTimeout(hideTimer);
                hideTimer = null;
            }
        }

        function isFocusedInside() {
            var ae = document.activeElement;
            return Boolean(active && ui && ae && (ae === active.img || ae === ui.left || ae === ui.right || ui.bar.contains(ae)));
        }

        function deactivate() {
            clearHideTimer();
            if (drag && drag.rafId && typeof window.cancelAnimationFrame === "function") {
                window.cancelAnimationFrame(drag.rafId);
            }
            if (!active) return;
            active.fig.classList.remove("cb-inline-resize-active", "is-resizing");
            active = null;
            pinned = false;
            drag = null;
            if (ui) {
                ui.left.classList.remove("is-active");
                ui.right.classList.remove("is-active");
                ui.left.remove();
                ui.right.remove();
                ui.bar.remove();
            }
        }

        function scheduleHide() {
            clearHideTimer();
            if (drag || pinned) return;
            hideTimer = window.setTimeout(function () {
                hideTimer = null;
                if (!drag && !pinned && !isFocusedInside()) deactivate();
            }, 180);
        }

        function bindHandle(handle, side) {
            function endDrag(e) {
                if (!drag || drag.handle !== handle) return;
                if (e && typeof e.pointerId === "number" && e.pointerId !== drag.pointerId) return;
                if (e && handle.hasPointerCapture && handle.hasPointerCapture(e.pointerId)) {
                    try { handle.releasePointerCapture(e.pointerId); } catch (_err) {}
                }
                var finishedDrag = drag;
                if (finishedDrag.rafId && typeof window.cancelAnimationFrame === "function") {
                    window.cancelAnimationFrame(finishedDrag.rafId);
                    finishedDrag.rafId = 0;
                }
                drag = null;
                handle.classList.remove("is-active");
                if (active) active.fig.classList.remove("is-resizing");
                inlineSuppressLightboxUntil = nowMs() + 300;
                if (finishedDrag.hasPendingMove) {
                    setPx(
                        finishedDrag.startW + (side === "right" ? 2 : -2) * (finishedDrag.pendingX - finishedDrag.startX),
                        true,
                        finishedDrag.metrics
                    );
                } else {
                    applyAndSync(true);
                }
            }

            handle.addEventListener("pointerdown", function (e) {
                if (!active || (e.pointerType === "mouse" && e.button !== 0)) return;
                e.preventDefault();
                e.stopPropagation();
                clearHideTimer();
                var proseW = getProseWidth(active.fig);
                var minW = Math.min(220, Math.max(120, Math.round(proseW * 0.45)));
                drag = {
                    handle: handle,
                    pointerId: e.pointerId,
                    startX: e.clientX,
                    startW: active.img.getBoundingClientRect().width,
                    pendingX: e.clientX,
                    hasPendingMove: false,
                    rafId: 0,
                    metrics: { proseW: proseW, minW: minW }
                };
                inlineSuppressLightboxUntil = nowMs() + 5000;
                if (handle.setPointerCapture) {
                    try { handle.setPointerCapture(e.pointerId); } catch (_err) {}
                }
                active.fig.classList.add("is-resizing");
                handle.classList.add("is-active");
            });

            handle.addEventListener("pointermove", function (e) {
                if (!drag || drag.handle !== handle || e.pointerId !== drag.pointerId) return;
                e.preventDefault();
                drag.pendingX = e.clientX;
                drag.hasPendingMove = true;
                if (drag.rafId) return;
                var activeDrag = drag;
                var flushDrag = function () {
                    if (drag !== activeDrag) return;
                    activeDrag.rafId = 0;
                    activeDrag.hasPendingMove = false;
                    // 居中缩放时单侧拖移 dx 对应总宽变化 ±2*dx，确保把手与指针贴合
                    setPx(
                        activeDrag.startW + (side === "right" ? 2 : -2) * (activeDrag.pendingX - activeDrag.startX),
                        false,
                        activeDrag.metrics
                    );
                };
                if (typeof window.requestAnimationFrame === "function") {
                    activeDrag.rafId = window.requestAnimationFrame(flushDrag);
                } else {
                    flushDrag();
                }
            });

            handle.addEventListener("pointerup", endDrag);
            handle.addEventListener("pointercancel", endDrag);
            handle.addEventListener("lostpointercapture", endDrag);
            handle.addEventListener("click", function (e) { e.preventDefault(); e.stopPropagation(); });
            handle.addEventListener("keydown", function (e) {
                if (!active) return;
                var proseW = getProseWidth(active.fig);
                var curW = Math.round(active.img.getBoundingClientRect().width);
                var delta = e.shiftKey ? 48 : 24;
                if (e.key === "ArrowRight" || e.key === "ArrowUp") { e.preventDefault(); setPx(curW + delta, true); }
                else if (e.key === "ArrowLeft" || e.key === "ArrowDown") { e.preventDefault(); setPx(curW - delta, true); }
                else if (e.key === "Home") { e.preventDefault(); setPx(Math.min(220, Math.round(proseW * 0.45)), true); }
                else if (e.key === "End") { e.preventDefault(); setPx(proseW, true); }
                else if (e.key === "0" || e.key === "Backspace") { e.preventDefault(); setPreset("default", true); }
                else if (e.key === "Escape") { e.preventDefault(); deactivate(); }
            });
        }

        function ensureUi() {
            if (ui) return ui;
            function makeHandle(side, label) {
                var el = document.createElement("div");
                el.className = "cb-inline-resize-handle cb-inline-resize-handle--" + side;
                el.setAttribute("data-cb-inline-resize-handle", side);
                el.setAttribute("role", "slider");
                el.setAttribute("tabindex", "0");
                el.setAttribute("aria-orientation", "horizontal");
                el.setAttribute("aria-label", label);
                el.innerHTML = '<span class="cb-inline-resize-handle-grip" aria-hidden="true"></span>';
                bindHandle(el, side);
                return el;
            }

            var left = makeHandle("left", "左侧等比缩放把手，拖拽或按方向键调整图片宽度");
            var right = makeHandle("right", "右侧等比缩放把手，拖拽或按方向键调整图片宽度");

            var bar = document.createElement("div");
            bar.className = "cb-inline-resize-controls";
            bar.setAttribute("data-cb-inline-resize-controls", "1");
            bar.setAttribute("role", "group");
            bar.setAttribute("aria-label", "图片显示尺寸控制");

            var btnDown = document.createElement("button");
            btnDown.type = "button";
            btnDown.className = "cb-inline-resize-btn cb-inline-resize-btn--icon";
            btnDown.setAttribute("data-cb-inline-resize-step", "down");
            btnDown.setAttribute("aria-label", "缩小图片宽度");
            btnDown.appendChild(makeSvg('<path d="M5 12h14"/>'));

            var select = document.createElement("select");
            select.className = "cb-inline-resize-select";
            select.setAttribute("aria-label", "图片显示宽度预设");
            select.innerHTML =
                '<option value="default">默认尺寸</option>' +
                '<option value="50">紧凑 · 50%</option>' +
                '<option value="65">适中 · 65%</option>' +
                '<option value="80">较大 · 80%</option>' +
                '<option value="100">正文满宽 · 100%</option>' +
                '<option value="custom" hidden>自定义</option>';

            var btnUp = document.createElement("button");
            btnUp.type = "button";
            btnUp.className = "cb-inline-resize-btn cb-inline-resize-btn--icon";
            btnUp.setAttribute("data-cb-inline-resize-step", "up");
            btnUp.setAttribute("aria-label", "放大图片宽度");
            btnUp.appendChild(makeSvg('<path d="M12 5v14M5 12h14"/>'));

            var btnReset = document.createElement("button");
            btnReset.type = "button";
            btnReset.className = "cb-inline-resize-btn";
            btnReset.setAttribute("data-cb-inline-resize-reset", "1");
            btnReset.disabled = true;
            btnReset.appendChild(makeSvg('<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>'));
            btnReset.appendChild(document.createTextNode("还原"));

            var readout = document.createElement("span");
            readout.className = "cb-inline-resize-readout";
            var live = document.createElement("span");
            live.className = "cb-inline-resize-sr-only";
            live.setAttribute("aria-live", "polite");
            live.setAttribute("aria-atomic", "true");

            bar.append(btnDown, select, btnUp, btnReset, readout, live);

            btnDown.addEventListener("click", function (e) { e.stopPropagation(); stepSize(-1); });
            btnUp.addEventListener("click", function (e) { e.stopPropagation(); stepSize(1); });
            btnReset.addEventListener("click", function (e) {
                e.stopPropagation();
                var hadFocus = document.activeElement === btnReset;
                setPreset("default", true);
                if (hadFocus && active && ui) ui.select.focus();
            });
            select.addEventListener("change", function (e) { e.stopPropagation(); setPreset(select.value, true); });
            bar.addEventListener("click", function (e) { e.stopPropagation(); });
            bar.addEventListener("keydown", function (e) { if (e.key === "Escape") { e.preventDefault(); deactivate(); } });

            [left, right, bar].forEach(function (node) {
                node.addEventListener("pointerenter", clearHideTimer);
                node.addEventListener("pointerleave", function (e) { if (e.pointerType !== "touch") scheduleHide(); });
            });

            ui = {
                left: left, right: right, bar: bar, btnDown: btnDown, btnUp: btnUp,
                btnReset: btnReset, select: select, defaultOpt: select.options[0],
                customOpt: select.options[select.options.length - 1], readout: readout, live: live
            };
            return ui;
        }

        function activate(target, shouldPin) {
            clearHideTimer();
            if (active && active.fig === target.fig) {
                if (shouldPin) pinned = true;
                applyAndSync(false);
                return;
            }
            deactivate();
            ensureUi();
            active = target;
            pinned = Boolean(shouldPin);
            target.fig.classList.add("cb-inline-resize-active");
            // 不包裹也不移动 <img>，把手留在 figure 内对齐图本体，工具条作为 figure 后继兄弟在文档流内真正占位
            target.img.insertAdjacentElement("afterend", ui.right);
            target.img.insertAdjacentElement("afterend", ui.left);
            target.fig.insertAdjacentElement("afterend", ui.bar);
            applyAndSync(false);
        }

        inlineDismissHook = deactivate;

        sections.forEach(function (section) {
            section.addEventListener("pointerover", function (e) {
                if (drag || e.pointerType === "touch" || (touchMq && touchMq.matches)) return;
                if (!e.target || e.target.tagName !== "IMG") return;
                var target = resolveEligibleFigure(e.target, section);
                if (target) activate(target, false);
            });

            section.addEventListener("pointerout", function (e) {
                if (drag || pinned || e.pointerType === "touch" || !active || e.target !== active.img) return;
                var rel = e.relatedTarget;
                if (rel && ui && (rel === ui.left || rel === ui.right || ui.bar.contains(rel))) return;
                scheduleHide();
            });

            section.addEventListener("focusin", function (e) {
                if (e.target && e.target.tagName === "IMG") {
                    if (nowMs() < inlineSuppressFocusUntil) return;
                    var target = resolveEligibleFigure(e.target, section);
                    if (target) activate(target, false);
                } else if (ui && (e.target === ui.left || e.target === ui.right || ui.bar.contains(e.target))) {
                    clearHideTimer();
                }
            });

            section.addEventListener("focusout", function () {
                if (!active || drag || pinned) return;
                window.setTimeout(function () {
                    if (active && !drag && !pinned && !isFocusedInside()) scheduleHide();
                }, 0);
            });

            // 点击各图惰性挂载的具名触屏按钮入口，精确激活该图控制条（不触发点图灯箱）
            section.addEventListener("click", function (e) {
                var triggerBtn = e.target && e.target.closest ? e.target.closest("[data-cb-inline-resize-trigger]") : null;
                if (!triggerBtn) return;
                e.preventDefault();
                e.stopPropagation();
                var target = resolveEligibleFigure(triggerBtn, section);
                if (target) activate(target, true);
            });
        });

        document.addEventListener("pointerdown", function (e) {
            if (!active || drag) return;
            if (active.fig.contains(e.target) || (ui && ui.bar.contains(e.target))) return;
            deactivate();
        }, { passive: true });

        // 移动端/触屏按视口惰性挂轻按钮（仅进视口的合格图各挂 1 枚原生 button，离开视口且无焦点时回收）
        function detachTrigger(fig) {
            var btn = fig.querySelector(":scope > [data-cb-inline-resize-trigger]");
            if (!btn || btn === document.activeElement || (active && active.fig === fig)) return;
            btn.remove();
        }

        function attachTrigger(fig) {
            if (fig.querySelector(":scope > [data-cb-inline-resize-trigger]")) return;
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "cb-inline-resize-trigger";
            btn.setAttribute("data-cb-inline-resize-trigger", "1");
            btn.setAttribute("aria-label", "调整当前图片尺寸");
            btn.textContent = "调整尺寸";
            fig.appendChild(btn);
        }

        function syncTouchObserver() {
            if (active) applyAndSync(false);
            if (!touchMq || typeof window.IntersectionObserver !== "function") return;
            if (!touchMq.matches) {
                if (triggerIo) { triggerIo.disconnect(); triggerIo = null; }
                sections.forEach(function (sec) {
                    sec.querySelectorAll("[data-cb-inline-resize-trigger]").forEach(function (b) { b.remove(); });
                });
                return;
            }
            if (triggerIo) return;
            triggerIo = new window.IntersectionObserver(function (entries) {
                entries.forEach(function (entry) {
                    if (entry.isIntersecting) attachTrigger(entry.target);
                    else detachTrigger(entry.target);
                });
            }, { rootMargin: "120px 0px" });
            sections.forEach(function (sec) {
                sec.querySelectorAll("figure.cb-image").forEach(function (fig) {
                    if (resolveEligibleFigure(fig, sec)) triggerIo.observe(fig);
                });
            });
        }

        syncTouchObserver();
        if (touchMq && typeof touchMq.addEventListener === "function") {
            touchMq.addEventListener("change", syncTouchObserver);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            initContentImageLightbox();
            initBlogInlineImageResize();
        });
    } else {
        initContentImageLightbox();
        initBlogInlineImageResize();
    }

    window.initContentImageLightbox = initContentImageLightbox;
    window.initBlogInlineImageResize = initBlogInlineImageResize;
})(window, document);
