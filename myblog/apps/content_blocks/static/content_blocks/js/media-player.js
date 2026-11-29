/**
 * 站内音视频公共播放器渐进增强层 (media-player.js)。
 *
 * 契约：
 * 1. 按需加载：页面没有站内音视频积木时不下载 vendor/videojs 资源；
 * 2. 同页互斥：任意站内音视频开始播放时暂停本页其它站内音视频；
 * 3. 安全降级：增强模块加载失败或未就绪时保持原生 controls；媒体本身异常显示明确错误提示；
 * 4. 前后台同源：导出 window.ContentBlocksMediaPlayers.{init, destroy} 供前台和 Wagtail 分栏复用。
 */

(function (window, document) {
    "use strict";

    var currentScript = document.currentScript ||
        document.querySelector("script[data-videojs-audio-url], script[data-videojs-video-url]");

    function resolveConfigUrl(attrName, fallback) {
        if (fallback) return fallback;
        if (currentScript && currentScript.getAttribute(attrName)) {
            return currentScript.getAttribute(attrName) || "";
        }
        var host = document.querySelector("[" + attrName + "]");
        return host ? host.getAttribute(attrName) || "" : "";
    }

    function getConfig() {
        return {
            audioUrl: resolveConfigUrl("data-videojs-audio-url", ""),
            videoUrl: resolveConfigUrl("data-videojs-video-url", ""),
            localeUrl: resolveConfigUrl("data-videojs-locale-url", ""),
            globalCssUrl: resolveConfigUrl("data-videojs-global-css-url", "")
        };
    }

    var globalCssReady = false;
    var localePromise = null;
    var modulePromises = { audio: null, video: null };
    var exclusiveListenerBound = false;
    var themeObserverBound = false;
    var transcriptStates = new WeakMap();
    var SVG_NS = "http://www.w3.org/2000/svg";

    function createSvgIcon(kind) {
        var svg = document.createElementNS(SVG_NS, "svg");
        svg.setAttribute("width", "16");
        svg.setAttribute("height", "16");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.75");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", kind === "chevron" ? "cb-audio-transcript-chevron" : "cb-audio-transcript-icon");

        if (kind === "chevron") {
            var poly = document.createElementNS(SVG_NS, "polyline");
            poly.setAttribute("points", "6 9 12 15 18 9");
            svg.appendChild(poly);
            return svg;
        }

        // 单色线条字幕/纪要图标
        var rect = document.createElementNS(SVG_NS, "rect");
        rect.setAttribute("x", "3");
        rect.setAttribute("y", "4");
        rect.setAttribute("width", "18");
        rect.setAttribute("height", "16");
        rect.setAttribute("rx", "2");
        svg.appendChild(rect);

        var lineDefs = [
            ["7", "17", "9", "9"],
            ["7", "13", "13", "13"],
            ["15", "17", "13", "13"],
            ["7", "17", "16", "16"]
        ];
        lineDefs.forEach(function (coords) {
            var line = document.createElementNS(SVG_NS, "line");
            line.setAttribute("x1", coords[0]);
            line.setAttribute("x2", coords[1]);
            line.setAttribute("y1", coords[2]);
            line.setAttribute("y2", coords[3]);
            svg.appendChild(line);
        });
        return svg;
    }

    function decodeVttEntities(text) {
        if (!text || text.indexOf("&") === -1) return text || "";
        var map = {
            amp: "&",
            lt: "<",
            gt: ">",
            nbsp: "\u00a0",
            lrm: "\u200e",
            rlm: "\u200f"
        };
        return text.replace(/&(amp|lt|gt|nbsp|lrm|rlm);/g, function (match, name) {
            return Object.prototype.hasOwnProperty.call(map, name) ? map[name] : match;
        });
    }

    function parseVttTimestamp(raw) {
        if (!raw) return NaN;
        var cleaned = raw.trim().replace(",", ".");
        var parts = cleaned.split(":");
        var hours = 0;
        var minutes = 0;
        var seconds = 0;
        if (parts.length === 3) {
            hours = parseInt(parts[0], 10);
            minutes = parseInt(parts[1], 10);
            seconds = parseFloat(parts[2]);
        } else if (parts.length === 2) {
            minutes = parseInt(parts[0], 10);
            seconds = parseFloat(parts[1]);
        } else {
            return NaN;
        }
        if (!Number.isFinite(hours) || !Number.isFinite(minutes) || !Number.isFinite(seconds)) {
            return NaN;
        }
        if (hours < 0 || minutes < 0 || seconds < 0) return NaN;
        return hours * 3600 + minutes * 60 + seconds;
    }

    function parseWebVTT(vttText) {
        if (!vttText || typeof vttText !== "string") return [];
        var normalized = vttText.replace(/^\uFEFF/, "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        var lines = normalized.split("\n");
        var i = 0;
        var total = lines.length;

        while (i < total && !lines[i].trim()) {
            i += 1;
        }
        if (i < total && /^WEBVTT(?:$|\s|\t|-)/.test(lines[i].trim())) {
            i += 1;
            while (i < total && lines[i].trim()) {
                i += 1;
            }
        }

        var cues = [];
        var needsSort = false;
        var prevStart = -1;

        while (i < total) {
            var line = lines[i].trim();
            if (!line) {
                i += 1;
                continue;
            }
            if (/^(NOTE|STYLE|REGION)(?:$|\s|\t)/.test(line)) {
                i += 1;
                while (i < total && lines[i].trim()) {
                    i += 1;
                }
                continue;
            }

            if (line.indexOf("-->") === -1) {
                if (i + 1 < total && lines[i + 1].indexOf("-->") !== -1) {
                    i += 1;
                    line = lines[i].trim();
                } else {
                    i += 1;
                    continue;
                }
            }

            var arrowIdx = line.indexOf("-->");
            var startToken = line.slice(0, arrowIdx).trim();
            var endSegment = line.slice(arrowIdx + 3).trim();
            var endToken = endSegment.split(/\s+/)[0] || "";
            var start = parseVttTimestamp(startToken);
            var end = parseVttTimestamp(endToken);
            i += 1;

            var payloadLines = [];
            while (i < total && lines[i].trim()) {
                payloadLines.push(lines[i].trim());
                i += 1;
            }

            if (!Number.isFinite(start) || !Number.isFinite(end) || !payloadLines.length) {
                continue;
            }
            if (end < start) end = start;
            if (start < prevStart) needsSort = true;
            prevStart = start;

            var text = decodeVttEntities(payloadLines.join("\n")).trim();
            if (text) {
                cues.push({ start: start, end: end, text: text });
            }
        }

        if (needsSort) {
            cues.sort(function (a, b) {
                return a.start - b.start;
            });
        }
        return cues;
    }

    function formatCueTimestamp(seconds) {
        var totalSec = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0));
        var h = Math.floor(totalSec / 3600);
        var m = Math.floor((totalSec % 3600) / 60);
        var s = totalSec % 60;
        var mm = (m < 10 ? "0" : "") + m;
        var ss = (s < 10 ? "0" : "") + s;
        if (h > 0) {
            var hh = (h < 10 ? "0" : "") + h;
            return hh + ":" + mm + ":" + ss;
        }
        return mm + ":" + ss;
    }

    function findActiveCueIndex(cues, currentTime) {
        if (!cues || !cues.length || !Number.isFinite(currentTime) || currentTime < 0) {
            return -1;
        }
        var lo = 0;
        var hi = cues.length - 1;
        var candidate = -1;
        while (lo <= hi) {
            var mid = (lo + hi) >> 1;
            if (cues[mid].start <= currentTime) {
                candidate = mid;
                lo = mid + 1;
            } else {
                hi = mid - 1;
            }
        }
        if (candidate === -1) return -1;
        if (currentTime <= cues[candidate].end) return candidate;
        return -1;
    }

    function appendHighlightedText(container, text, query) {
        if (!query) {
            container.textContent = text;
            return;
        }
        var lowerText = text.toLowerCase();
        var lowerQuery = query.toLowerCase();
        var qLen = lowerQuery.length;
        if (!qLen) {
            container.textContent = text;
            return;
        }
        var pos = 0;
        var idx = lowerText.indexOf(lowerQuery, pos);
        while (idx !== -1) {
            if (idx > pos) {
                container.appendChild(document.createTextNode(text.slice(pos, idx)));
            }
            var mark = document.createElement("mark");
            mark.className = "cb-transcript-mark";
            mark.textContent = text.slice(idx, idx + qLen);
            container.appendChild(mark);
            pos = idx + qLen;
            idx = lowerText.indexOf(lowerQuery, pos);
        }
        if (pos < text.length) {
            container.appendChild(document.createTextNode(text.slice(pos)));
        }
    }

    function mountAudioTranscript(wrapper, media) {
        if (!wrapper || !media) return;
        if (transcriptStates.has(wrapper) || wrapper.querySelector(".cb-audio-transcript")) {
            return;
        }

        var trackNodes = media.querySelectorAll("track");
        var tracks = [];
        trackNodes.forEach(function (trackEl) {
            var src = (trackEl.getAttribute("src") || "").trim();
            if (!src) return;
            tracks.push({
                src: src,
                srclang: (trackEl.getAttribute("srclang") || "").trim(),
                label: (trackEl.getAttribute("label") || "").trim(),
                kind: (trackEl.getAttribute("kind") || "metadata").trim(),
                isDefault: trackEl.hasAttribute("default") || trackEl.default === true
            });
        });
        if (!tracks.length) return;

        var defaultIdx = 0;
        for (var tIdx = 0; tIdx < tracks.length; tIdx += 1) {
            if (tracks[tIdx].isDefault) {
                defaultIdx = tIdx;
                break;
            }
        }

        var details = document.createElement("details");
        details.className = "cb-audio-transcript";

        var summary = document.createElement("summary");
        summary.className = "cb-audio-transcript-summary";

        var summaryTitleWrap = document.createElement("span");
        summaryTitleWrap.className = "cb-audio-transcript-summary-title";
        summaryTitleWrap.appendChild(createSvgIcon("transcript"));

        var titleTextEl = document.createElement("span");
        if (tracks.length === 1) {
            titleTextEl.textContent = tracks[0].label || "字幕 / 歌词 / 会议纪要";
        } else {
            titleTextEl.textContent = "字幕 / 歌词 / 会议纪要（共 " + tracks.length + " 条轨）";
        }
        summaryTitleWrap.appendChild(titleTextEl);
        summary.appendChild(summaryTitleWrap);

        var toggleMeta = document.createElement("span");
        toggleMeta.className = "cb-audio-transcript-toggle";
        var toggleHint = document.createElement("span");
        toggleHint.className = "cb-audio-transcript-toggle-hint";
        toggleHint.textContent = "展开查看";
        toggleMeta.appendChild(toggleHint);
        toggleMeta.appendChild(createSvgIcon("chevron"));
        summary.appendChild(toggleMeta);
        details.appendChild(summary);

        var bodyEl = document.createElement("div");
        bodyEl.className = "cb-audio-transcript-body";

        var toolbar = document.createElement("div");
        toolbar.className = "cb-audio-transcript-toolbar";

        var selectEl = null;
        if (tracks.length > 1) {
            selectEl = document.createElement("select");
            selectEl.className = "cb-audio-transcript-select";
            selectEl.setAttribute("aria-label", "选择字幕轨");
            tracks.forEach(function (track, idx) {
                var opt = document.createElement("option");
                opt.value = String(idx);
                if (track.label) {
                    opt.textContent = track.label;
                } else if (track.srclang) {
                    opt.textContent = "轨道 " + (idx + 1) + " (" + track.srclang + ")";
                } else {
                    opt.textContent = "轨道 " + (idx + 1);
                }
                if (idx === defaultIdx) {
                    opt.selected = true;
                }
                selectEl.appendChild(opt);
            });
            toolbar.appendChild(selectEl);
        }

        var searchInput = document.createElement("input");
        searchInput.type = "search";
        searchInput.className = "cb-audio-transcript-search";
        searchInput.placeholder = "搜索关键词（如发言人、要点）...";
        searchInput.setAttribute("aria-label", "搜索字幕内容");
        toolbar.appendChild(searchInput);

        var countEl = document.createElement("span");
        countEl.className = "cb-audio-transcript-count";
        countEl.setAttribute("aria-live", "polite");
        toolbar.appendChild(countEl);

        bodyEl.appendChild(toolbar);

        var errorEl = document.createElement("div");
        errorEl.className = "cb-audio-transcript-error";
        errorEl.setAttribute("role", "alert");
        errorEl.hidden = true;
        bodyEl.appendChild(errorEl);

        var emptyEl = document.createElement("div");
        emptyEl.className = "cb-audio-transcript-empty";
        emptyEl.hidden = true;
        bodyEl.appendChild(emptyEl);

        var listEl = document.createElement("div");
        listEl.className = "cb-audio-transcript-list";
        listEl.setAttribute("role", "region");
        listEl.setAttribute("aria-label", "同步字幕列表");
        bodyEl.appendChild(listEl);

        details.appendChild(bodyEl);

        var stage = wrapper.querySelector(".cb-media-stage");
        if (stage && stage.parentNode === wrapper) {
            stage.insertAdjacentElement("afterend", details);
        } else {
            wrapper.appendChild(details);
        }

        var mainAbort = typeof AbortController === "function" ? new AbortController() : null;
        var listeners = [];
        var state = {
            destroyed: false,
            tracks: tracks,
            currentTrackIndex: defaultIdx,
            loadedSrc: null,
            activeLoadId: 0,
            fetchController: null,
            cache: new Map(),
            cues: [],
            cueButtonsByIndex: new Map(),
            activeCueIndex: -1,
            searchQuery: "",
            userScrollUntil: 0,
            lastProgrammaticScrollAt: 0,
            destroy: null
        };

        function addTrackedListener(target, eventName, handler, options) {
            if (!target) return;
            var opts = options;
            if (mainAbort) {
                if (typeof opts === "boolean") {
                    opts = { capture: opts, signal: mainAbort.signal };
                } else if (opts && typeof opts === "object") {
                    opts = Object.assign({}, opts, { signal: mainAbort.signal });
                } else {
                    opts = { signal: mainAbort.signal };
                }
            }
            target.addEventListener(eventName, handler, opts);
            listeners.push({ target: target, eventName: eventName, handler: handler, options: opts });
        }

        function setStatusBoxes(errorMessage, emptyMessage) {
            if (errorMessage) {
                errorEl.textContent = errorMessage;
                errorEl.hidden = false;
            } else {
                errorEl.textContent = "";
                errorEl.hidden = true;
            }
            if (emptyMessage) {
                emptyEl.textContent = emptyMessage;
                emptyEl.hidden = false;
            } else {
                emptyEl.textContent = "";
                emptyEl.hidden = true;
            }
        }

        function scrollCueIntoContainer(btn) {
            if (!btn || !details.open || state.searchQuery.trim()) return;
            var now = Date.now();
            if (now < state.userScrollUntil) return;
            if (listEl.scrollHeight <= listEl.clientHeight) return;

            var listRect = listEl.getBoundingClientRect();
            var btnRect = btn.getBoundingClientRect();
            var delta = (btnRect.top - listRect.top) - (listEl.clientHeight / 2) + (btnRect.height / 2);
            var maxScroll = Math.max(0, listEl.scrollHeight - listEl.clientHeight);
            var targetTop = Math.max(0, Math.min(maxScroll, listEl.scrollTop + delta));

            state.lastProgrammaticScrollAt = now;
            var reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
            if (typeof listEl.scrollTo === "function") {
                listEl.scrollTo({
                    top: targetTop,
                    behavior: reducedMotion ? "auto" : "smooth"
                });
            } else {
                listEl.scrollTop = targetTop;
            }
        }

        function setActiveCueIndex(nextIdx, shouldScroll) {
            if (state.activeCueIndex === nextIdx) return;
            if (state.activeCueIndex >= 0) {
                var prevBtn = state.cueButtonsByIndex.get(state.activeCueIndex);
                if (prevBtn) {
                    prevBtn.classList.remove("is-active");
                    prevBtn.removeAttribute("aria-current");
                }
            }
            state.activeCueIndex = nextIdx;
            if (nextIdx >= 0) {
                var nextBtn = state.cueButtonsByIndex.get(nextIdx);
                if (nextBtn) {
                    nextBtn.classList.add("is-active");
                    nextBtn.setAttribute("aria-current", "true");
                    if (shouldScroll) {
                        scrollCueIntoContainer(nextBtn);
                    }
                }
            }
        }

        function syncActiveCueFromMedia(shouldScroll) {
            if (!state.cues.length) {
                setActiveCueIndex(-1, false);
                return;
            }
            var idx = findActiveCueIndex(state.cues, media.currentTime);
            setActiveCueIndex(idx, shouldScroll);
        }

        function renderCueList() {
            state.cueButtonsByIndex.clear();
            while (listEl.firstChild) {
                listEl.removeChild(listEl.firstChild);
            }

            var cues = state.cues;
            var query = state.searchQuery.trim();
            if (!cues.length) {
                countEl.textContent = "";
                listEl.hidden = true;
                return;
            }

            var lowerQuery = query.toLowerCase();
            var frag = document.createDocumentFragment();
            var matchedCount = 0;

            for (var i = 0; i < cues.length; i += 1) {
                var cue = cues[i];
                if (lowerQuery && cue.text.toLowerCase().indexOf(lowerQuery) === -1) {
                    continue;
                }
                matchedCount += 1;

                var btn = document.createElement("button");
                btn.type = "button";
                btn.className = "cb-transcript-cue";
                btn.setAttribute("data-start", String(cue.start));
                btn.setAttribute("data-cue-index", String(i));

                var timeSpan = document.createElement("span");
                timeSpan.className = "cb-transcript-time";
                timeSpan.textContent = formatCueTimestamp(cue.start);
                btn.appendChild(timeSpan);

                var textSpan = document.createElement("span");
                textSpan.className = "cb-transcript-text";
                appendHighlightedText(textSpan, cue.text, query);
                btn.appendChild(textSpan);

                if (i === state.activeCueIndex) {
                    btn.classList.add("is-active");
                    btn.setAttribute("aria-current", "true");
                }

                state.cueButtonsByIndex.set(i, btn);
                frag.appendChild(btn);
            }

            if (query) {
                countEl.textContent = "匹配 " + matchedCount + " / " + cues.length + " 条";
                if (matchedCount === 0) {
                    listEl.hidden = true;
                    setStatusBoxes("", "未找到包含“" + query + "”的内容");
                } else {
                    listEl.hidden = false;
                    setStatusBoxes("", "");
                    listEl.appendChild(frag);
                }
            } else {
                countEl.textContent = "共 " + cues.length + " 条";
                listEl.hidden = false;
                setStatusBoxes("", "");
                listEl.appendChild(frag);
            }
        }

        function loadTrack(trackIndex) {
            var track = state.tracks[trackIndex];
            if (!track || state.destroyed) return;
            state.currentTrackIndex = trackIndex;

            if (state.fetchController) {
                state.fetchController.abort();
                state.fetchController = null;
            }

            if (state.cache.has(track.src)) {
                state.loadedSrc = track.src;
                state.cues = state.cache.get(track.src);
                state.activeCueIndex = -1;
                renderCueList();
                if (!state.cues.length) {
                    setStatusBoxes("", "该字幕轨暂无内容");
                } else {
                    syncActiveCueFromMedia(true);
                }
                return;
            }

            var loadId = ++state.activeLoadId;
            var fetchAbort = typeof AbortController === "function" ? new AbortController() : null;
            state.fetchController = fetchAbort;
            state.cues = [];
            state.activeCueIndex = -1;
            while (listEl.firstChild) {
                listEl.removeChild(listEl.firstChild);
            }
            listEl.hidden = true;
            countEl.textContent = "";
            setStatusBoxes("", "正在加载字幕内容…");

            window.fetch(track.src, {
                method: "GET",
                credentials: "same-origin",
                signal: fetchAbort ? fetchAbort.signal : undefined
            }).then(function (resp) {
                if (!resp.ok) {
                    throw new Error("HTTP " + resp.status);
                }
                return resp.text();
            }).then(function (vttText) {
                if (state.destroyed || loadId !== state.activeLoadId) return;
                var parsed = parseWebVTT(vttText);
                state.cache.set(track.src, parsed);
                state.loadedSrc = track.src;
                state.cues = parsed;
                state.activeCueIndex = -1;
                renderCueList();
                if (!parsed.length) {
                    setStatusBoxes("", "该字幕轨暂无内容");
                } else {
                    syncActiveCueFromMedia(true);
                }
            }).catch(function (err) {
                if (err && err.name === "AbortError") return;
                if (state.destroyed || loadId !== state.activeLoadId) return;
                state.loadedSrc = null;
                state.cues = [];
                listEl.hidden = true;
                countEl.textContent = "";
                setStatusBoxes("字幕加载失败，请稍后重试（不影响音频正常播放）。", "");
            });
        }

        addTrackedListener(details, "toggle", function () {
            toggleHint.textContent = details.open ? "收起" : "展开查看";
            if (details.open) {
                var currentTrack = state.tracks[state.currentTrackIndex];
                if (currentTrack && state.loadedSrc !== currentTrack.src) {
                    loadTrack(state.currentTrackIndex);
                } else if (state.cues.length) {
                    syncActiveCueFromMedia(true);
                }
            }
        });

        if (selectEl) {
            addTrackedListener(selectEl, "change", function () {
                var nextIdx = parseInt(selectEl.value, 10);
                if (!Number.isFinite(nextIdx) || nextIdx < 0 || nextIdx >= state.tracks.length) return;
                loadTrack(nextIdx);
            });
        }

        addTrackedListener(searchInput, "input", function () {
            state.searchQuery = searchInput.value || "";
            renderCueList();
            if (!state.searchQuery.trim()) {
                syncActiveCueFromMedia(true);
            }
        });

        addTrackedListener(listEl, "click", function (event) {
            var btn = event.target && event.target.closest ? event.target.closest(".cb-transcript-cue") : null;
            if (!btn || !listEl.contains(btn)) return;
            var start = parseFloat(btn.getAttribute("data-start"));
            var cueIdx = parseInt(btn.getAttribute("data-cue-index"), 10);
            if (!Number.isFinite(start)) return;
            // 点击定位后清除手动滚动冷却，并立刻更新高亮便于点哪听哪
            state.userScrollUntil = 0;
            try {
                media.currentTime = start;
            } catch (_err) {}
            if (Number.isFinite(cueIdx)) {
                setActiveCueIndex(cueIdx, false);
            }
            if (media.paused) {
                try {
                    var playPromise = media.play();
                    if (playPromise && typeof playPromise.catch === "function") {
                        playPromise.catch(function () {});
                    }
                } catch (_err2) {}
            }
        });

        function markUserScrolling() {
            state.userScrollUntil = Date.now() + 3000;
        }
        addTrackedListener(listEl, "wheel", markUserScrolling, { passive: true });
        addTrackedListener(listEl, "touchstart", markUserScrolling, { passive: true });
        addTrackedListener(listEl, "pointerdown", markUserScrolling, { passive: true });
        addTrackedListener(listEl, "scroll", function () {
            if (Date.now() - state.lastProgrammaticScrollAt > 600) {
                state.userScrollUntil = Date.now() + 3000;
            }
        }, { passive: true });

        addTrackedListener(media, "timeupdate", function () {
            if (!details.open || !state.cues.length) return;
            syncActiveCueFromMedia(true);
        });

        state.destroy = function () {
            state.destroyed = true;
            if (state.fetchController) {
                state.fetchController.abort();
                state.fetchController = null;
            }
            if (mainAbort) {
                mainAbort.abort();
            } else {
                listeners.forEach(function (item) {
                    item.target.removeEventListener(item.eventName, item.handler, item.options);
                });
            }
            listeners.length = 0;
            state.cache.clear();
            state.cueButtonsByIndex.clear();
            state.cues = [];
            if (details.parentNode) {
                details.remove();
            }
            transcriptStates.delete(wrapper);
        };

        transcriptStates.set(wrapper, state);
    }

    function getResolvedTheme() {
        var html = document.documentElement;
        if (html.getAttribute("data-theme") === "dark" || html.classList.contains("w-theme-dark")) {
            return "dark";
        }
        return "light";
    }

    function applyColorScheme(target) {
        if (!target) return;
        target.style.colorScheme = getResolvedTheme();
    }

    function ensureThemeSync() {
        if (themeObserverBound || typeof MutationObserver !== "function") return;
        themeObserverBound = true;
        var observer = new MutationObserver(function () {
            document.querySelectorAll(".cb-vjs-audio-player, .cb-vjs-video-player").forEach(applyColorScheme);
        });
        observer.observe(document.documentElement, {
            attributes: true,
            attributeFilter: ["data-theme", "class"]
        });
    }

    function bindExclusivePlayback() {
        if (exclusiveListenerBound) return;
        exclusiveListenerBound = true;
        document.addEventListener("play", function (event) {
            var active = event.target;
            if (!active || (active.tagName !== "AUDIO" && active.tagName !== "VIDEO")) return;
            if (!active.closest("[data-cb-media-kind]")) return;
            document.querySelectorAll("[data-cb-media-kind] audio, [data-cb-media-kind] video").forEach(function (other) {
                if (other !== active && !other.paused) {
                    try {
                        other.pause();
                    } catch (_err) {
                        // 忽略并发状态切换导致的暂停异常
                    }
                }
            });
        }, true);
    }

    function ensureGlobalCss() {
        var cssUrl = getConfig().globalCssUrl;
        if (globalCssReady || !cssUrl) return;
        if (document.querySelector('link[data-cb-videojs-global="true"]')) {
            globalCssReady = true;
            return;
        }
        var link = document.createElement("link");
        link.rel = "stylesheet";
        link.href = cssUrl;
        link.setAttribute("data-cb-videojs-global", "true");
        document.head.appendChild(link);
        globalCssReady = true;
    }

    function ensureLocale() {
        var localeUrl = getConfig().localeUrl;
        if (!localeUrl) return Promise.resolve();
        if (!localePromise) {
            localePromise = import(localeUrl).catch(function () {
                // 语言包加载失败不影响播放器核心运行，保留默认文案
            });
        }
        return localePromise;
    }

    function loadKindModule(kind) {
        var cfg = getConfig();
        var url = kind === "audio" ? cfg.audioUrl : cfg.videoUrl;
        if (!url) return Promise.reject(new Error("Missing Video.js entry URL for " + kind));
        if (!modulePromises[kind]) {
            ensureGlobalCss();
            modulePromises[kind] = ensureLocale().then(function () {
                return import(url);
            }).catch(function (err) {
                modulePromises[kind] = null;
                throw err;
            });
        }
        return modulePromises[kind];
    }

    function showMediaError(wrapper, message) {
        if (!wrapper) return;
        var box = wrapper.querySelector(".cb-media-error");
        if (!box) {
            box = document.createElement("div");
            box.className = "cb-media-error";
            box.setAttribute("role", "alert");
            wrapper.appendChild(box);
        }
        box.textContent = message;
    }

    function clearMediaError(wrapper) {
        if (!wrapper) return;
        var box = wrapper.querySelector(".cb-media-error");
        if (box) box.remove();
    }

    function updateVideoAspectRatio(video, skin) {
        if (!video || !skin) return;
        if (video.videoWidth > 0 && video.videoHeight > 0) {
            skin.style.aspectRatio = video.videoWidth + " / " + video.videoHeight;
        }
    }

    function attachMediaStateListeners(wrapper, media, skin, kind) {
        if (!media || media.dataset.cbListenersBound === "true") return;
        media.dataset.cbListenersBound = "true";

        media.addEventListener("error", function () {
            showMediaError(
                wrapper,
                kind === "audio"
                    ? "音频暂时无法播放：文件可能缺失、无访问权限或格式不受当前浏览器支持。"
                    : "视频暂时无法播放：文件可能缺失、无访问权限或格式不受当前浏览器支持。"
            );
        });
        media.addEventListener("canplay", function () {
            clearMediaError(wrapper);
        });
        if (kind === "video") {
            media.addEventListener("loadedmetadata", function () {
                updateVideoAspectRatio(media, skin || media.closest("video-skin"));
            });
            if (media.readyState >= 1) {
                updateVideoAspectRatio(media, skin || media.closest("video-skin"));
            }
        }
    }

    function waitForSkinControls(skinTag, skinEl, timeoutMs) {
        if (!window.customElements) {
            return Promise.reject(new Error("CustomElements unavailable"));
        }
        return new Promise(function (resolve, reject) {
            var frame;
            var timer = window.setTimeout(function () {
                window.cancelAnimationFrame(frame);
                reject(new Error("Skin upgrade timed out"));
            }, timeoutMs || 6000);

            // 注册自定义元素不等于其内部控件已渲染，不能只等一帧。
            function check() {
                if (window.customElements.get(skinTag) &&
                    skinEl.shadowRoot && skinEl.shadowRoot.querySelector("media-play-button")) {
                    window.clearTimeout(timer);
                    resolve();
                } else {
                    frame = window.requestAnimationFrame(check);
                }
            }
            check();
        });
    }

    function upgradeOneWrapper(wrapper) {
        var kind = wrapper.getAttribute("data-cb-media-kind");
        if (kind !== "audio" && kind !== "video") return;
        if (wrapper.getAttribute("data-cb-media-init") === "pending" ||
            wrapper.getAttribute("data-cb-media-init") === "ready") {
            return;
        }

        var media = wrapper.querySelector(kind);
        if (!media) return;

        wrapper.setAttribute("data-cb-media-init", "pending");
        clearMediaError(wrapper);

        var playerTag = kind === "audio" ? "audio-player" : "video-player";
        var skinTag = kind === "audio" ? "audio-skin" : "video-skin";
        var existingSkin = media.closest(skinTag);

        attachMediaStateListeners(wrapper, media, existingSkin, kind);
        if (kind === "audio") {
            mountAudioTranscript(wrapper, media);
        }

        loadKindModule(kind).then(function () {
            if (!wrapper.isConnected || !media.isConnected) return;

            var playerEl = media.closest(playerTag);
            var skinEl = media.closest(skinTag);
            if (!playerEl || !skinEl) {
                playerEl = document.createElement(playerTag);
                playerEl.className = kind === "audio" ? "cb-vjs-audio-player" : "cb-vjs-video-player";
                skinEl = document.createElement(skinTag);
                skinEl.className = kind === "audio" ? "cb-vjs-audio-skin" : "cb-vjs-video-skin";
                applyColorScheme(playerEl);
                var stage = wrapper.querySelector(".cb-media-stage") || media.parentNode;
                stage.insertBefore(playerEl, media);
                skinEl.appendChild(media);
                playerEl.appendChild(skinEl);
                if (kind === "video") {
                    updateVideoAspectRatio(media, skinEl);
                }
            }

            return waitForSkinControls(skinTag, skinEl, 6000).then(function () {
                if (!wrapper.isConnected || !media.isConnected) return;
                media.controls = false;
                media.removeAttribute("controls");
                wrapper.setAttribute("data-cb-media-init", "ready");
            });
        }).catch(function () {
            if (!media || !media.isConnected) return;
            // 增强失败时确保还原浏览器原生控件
            var playerEl = media.closest(playerTag);
            if (playerEl && playerEl.parentNode) {
                playerEl.parentNode.insertBefore(media, playerEl);
                playerEl.remove();
            }
            media.controls = true;
            media.setAttribute("controls", "");
            wrapper.setAttribute("data-cb-media-init", "native-fallback");
        });
    }

    function initMediaPlayers(root) {
        var container = root || document;
        var targets = [];
        if (container.nodeType === 1 && container.hasAttribute && container.hasAttribute("data-cb-media-kind")) {
            targets.push(container);
        }
        container.querySelectorAll("[data-cb-media-kind]").forEach(function (el) {
            targets.push(el);
        });
        if (!targets.length) return;

        bindExclusivePlayback();
        ensureThemeSync();
        targets.forEach(upgradeOneWrapper);
    }

    function destroyMediaPlayers(root) {
        var container = root || document;
        var targets = [];
        if (container.nodeType === 1 && container.hasAttribute && container.hasAttribute("data-cb-media-kind")) {
            targets.push(container);
        }
        container.querySelectorAll("[data-cb-media-kind]").forEach(function (el) {
            targets.push(el);
        });
        targets.forEach(function (wrapper) {
            var transcriptState = transcriptStates.get(wrapper);
            if (transcriptState && typeof transcriptState.destroy === "function") {
                transcriptState.destroy();
            }
            wrapper.querySelectorAll(".cb-audio-transcript").forEach(function (el) {
                el.remove();
            });
            wrapper.querySelectorAll("audio, video").forEach(function (media) {
                try {
                    media.pause();
                } catch (_err) {}
                media.removeAttribute("src");
                try {
                    media.load();
                } catch (_err2) {}
            });
            wrapper.removeAttribute("data-cb-media-init");
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            initMediaPlayers(document);
        });
    } else {
        initMediaPlayers(document);
    }

    window.ContentBlocksMediaPlayers = {
        init: initMediaPlayers,
        destroy: destroyMediaPlayers
    };
})(window, document);
