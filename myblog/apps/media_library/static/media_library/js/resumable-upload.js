/**
 * 4GB 大文件后台 8 MiB 分片断点续传前端控制器 (resumable-upload.js)
 * 安全约束：严禁使用 innerHTML 渲染文件名、状态或后端错误，统一使用 textContent。
 */
(function (window, document) {
    "use strict";

    var SAMPLE_BYTES = 64 * 1024;
    var DEFAULT_PART_SIZE = 8 * 1024 * 1024;
    var MAX_PART_RETRIES = 3;
    var RETRY_DELAYS_MS = [1000, 2000, 4000];
    var STORAGE_PREFIX = "ml_upload_session_v1:";
    var TERMINAL_SESSION_STATUSES = {
        completed: true,
        aborted: true,
        aborting: true,
        expired: true,
        failed: true,
        failed_pending_cleanup: true
    };

    function getCsrfToken(root) {
        var input = (root && root.querySelector('input[name="csrfmiddlewaretoken"]')) ||
            document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) {
            return input.value;
        }
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    function ensureTrailingSlash(url) {
        var text = String(url || "").trim();
        if (!text) return "/";
        return text.endsWith("/") ? text : text + "/";
    }

    function isSafeRelativeOrSameOriginUrl(url) {
        var text = String(url || "").trim();
        if (!text) return false;
        if (text.startsWith("/") && !text.startsWith("//")) {
            return true;
        }
        try {
            var parsed = new URL(text, window.location.origin);
            return parsed.origin === window.location.origin;
        } catch (_err) {
            return false;
        }
    }

    function formatBytes(bytes) {
        var value = Number(bytes);
        if (!Number.isFinite(value) || value <= 0) {
            return "0 B";
        }
        var units = ["B", "KiB", "MiB", "GiB", "TiB"];
        var idx = 0;
        while (value >= 1024 && idx < units.length - 1) {
            value /= 1024;
            idx += 1;
        }
        var digits = idx === 0 ? 0 : (value >= 100 ? 1 : 2);
        return value.toFixed(digits) + " " + units[idx];
    }

    function formatSpeed(bytesPerSecond) {
        if (!Number.isFinite(bytesPerSecond) || bytesPerSecond <= 0) {
            return "0 B/s";
        }
        return formatBytes(bytesPerSecond) + "/s";
    }

    function stripExtension(filename) {
        var name = String(filename || "").trim();
        var dotIdx = name.lastIndexOf(".");
        if (dotIdx > 0) {
            return name.slice(0, dotIdx);
        }
        return name;
    }

    function getExtension(filename) {
        var name = String(filename || "").trim().toLowerCase();
        var dotIdx = name.lastIndexOf(".");
        if (dotIdx < 0) {
            return "";
        }
        return name.slice(dotIdx);
    }

    function generateIdempotencyKey() {
        if (window.crypto && typeof window.crypto.randomUUID === "function") {
            return window.crypto.randomUUID();
        }
        var template = "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx";
        return template.replace(/[xy]/g, function (ch) {
            var r = Math.floor(Math.random() * 16);
            var v = ch === "x" ? r : ((r & 0x3) | 0x8);
            return v.toString(16);
        });
    }

    function readBlobAsArrayBuffer(blob) {
        if (blob && typeof blob.arrayBuffer === "function") {
            return blob.arrayBuffer();
        }
        return new Promise(function (resolve, reject) {
            var reader = new window.FileReader();
            reader.onload = function () {
                resolve(reader.result);
            };
            reader.onerror = function () {
                reject(reader.error || new Error("读取文件分片失败"));
            };
            reader.readAsArrayBuffer(blob);
        });
    }

    function toHexString(buffer) {
        var bytes = new Uint8Array(buffer);
        var out = "";
        for (var i = 0; i < bytes.length; i += 1) {
            var hex = bytes[i].toString(16);
            out += hex.length === 1 ? "0" + hex : hex;
        }
        return out;
    }

    function fnv1a64Hex(bytes) {
        if (typeof BigInt === "function") {
            var hash = BigInt("0xcbf29ce484222325");
            var prime = BigInt("0x100000001b3");
            var mask = BigInt("0xffffffffffffffff");
            for (var i = 0; i < bytes.length; i += 1) {
                hash ^= BigInt(bytes[i]);
                hash = (hash * prime) & mask;
            }
            return hash.toString(16).padStart(16, "0");
        }
        // 无 BigInt 环境的 64-bit 双路 FNV-1a 兜底
        var h1 = 0x811c9dc5;
        var h2 = 0x811c9dc5;
        for (var j = 0; j < bytes.length; j += 1) {
            h1 = Math.imul(h1 ^ bytes[j], 0x01000193) >>> 0;
            h2 = Math.imul(h2 ^ bytes[bytes.length - 1 - j], 0x01000193) >>> 0;
        }
        return h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0");
    }

    async function computeSamplingFingerprint(file) {
        var size = Number(file.size || 0);
        var slices = [];

        if (size <= SAMPLE_BYTES) {
            slices.push(file.slice(0, size));
        } else if (size <= SAMPLE_BYTES * 2) {
            slices.push(file.slice(0, SAMPLE_BYTES));
            slices.push(file.slice(SAMPLE_BYTES, size));
        } else {
            var midStart = Math.floor((size - SAMPLE_BYTES) / 2);
            slices.push(file.slice(0, SAMPLE_BYTES));
            slices.push(file.slice(midStart, midStart + SAMPLE_BYTES));
            slices.push(file.slice(size - SAMPLE_BYTES, size));
        }

        var buffers = await Promise.all(slices.map(readBlobAsArrayBuffer));
        var totalSampleLen = 8;
        for (var i = 0; i < buffers.length; i += 1) {
            totalSampleLen += buffers[i].byteLength;
        }

        var payload = new Uint8Array(totalSampleLen);
        var view = new DataView(payload.buffer);
        var hi = Math.floor(size / 4294967296);
        var lo = size >>> 0;
        view.setUint32(0, hi, false);
        view.setUint32(4, lo, false);

        var offset = 8;
        for (var j = 0; j < buffers.length; j += 1) {
            var chunk = new Uint8Array(buffers[j]);
            payload.set(chunk, offset);
            offset += chunk.byteLength;
        }

        if (window.crypto && window.crypto.subtle && typeof window.crypto.subtle.digest === "function") {
            var digest = await window.crypto.subtle.digest("SHA-256", payload.buffer);
            return toHexString(digest);
        }
        return fnv1a64Hex(payload);
    }

    function sleepWithSignal(ms, signal) {
        return new Promise(function (resolve, reject) {
            if (signal && signal.aborted) {
                var abortErr = new Error("Aborted");
                abortErr.name = "AbortError";
                reject(abortErr);
                return;
            }
            var timerId = window.setTimeout(function () {
                if (signal && onAbort) {
                    signal.removeEventListener("abort", onAbort);
                }
                resolve();
            }, ms);

            function onAbort() {
                window.clearTimeout(timerId);
                var err = new Error("Aborted");
                err.name = "AbortError";
                reject(err);
            }

            if (signal) {
                signal.addEventListener("abort", onAbort, { once: true });
            }
        });
    }

    async function safeParseJson(response) {
        try {
            return await response.json();
        } catch (_err) {
            return null;
        }
    }

    function extractErrorMessage(response, data, fallback) {
        if (data && typeof data.error === "string" && data.error.trim()) {
            return data.error.trim();
        }
        if (data && typeof data.detail === "string" && data.detail.trim()) {
            return data.detail.trim();
        }
        if (response && response.status) {
            return fallback + "（HTTP " + String(response.status) + "）";
        }
        return fallback;
    }

    function readSavedSessionId(storageKey) {
        try {
            var raw = window.localStorage.getItem(storageKey);
            if (!raw) return "";
            var parsed = JSON.parse(raw);
            if (parsed && typeof parsed.session_id === "string") {
                return parsed.session_id.trim();
            }
            return "";
        } catch (_err) {
            return "";
        }
    }

    function writeSavedSessionId(storageKey, sessionId, file) {
        try {
            window.localStorage.setItem(
                storageKey,
                JSON.stringify({
                    session_id: sessionId,
                    original_name: file ? file.name : "",
                    expected_size: file ? file.size : 0,
                    updated_at: Date.now()
                })
            );
        } catch (_err) {
            // localStorage 在隐私模式或配额满时忽略，不影响当次上传
        }
    }

    function removeSavedSessionId(storageKey) {
        if (!storageKey) return;
        try {
            window.localStorage.removeItem(storageKey);
        } catch (_err) {
            // 忽略存储异常
        }
    }

    function computePartByteLength(fileSize, partSize, partNumber, totalParts) {
        if (!fileSize || !partSize || partNumber < 1 || partNumber > totalParts) {
            return 0;
        }
        var start = (partNumber - 1) * partSize;
        var end = Math.min(fileSize, start + partSize);
        return Math.max(0, end - start);
    }

    function computeUploadedBytes(fileSize, partSize, totalParts, uploadedParts) {
        var sum = 0;
        uploadedParts.forEach(function (partNum) {
            sum += computePartByteLength(fileSize, partSize, partNum, totalParts);
        });
        return Math.min(fileSize, sum);
    }

    function initResumableUploader(root) {
        var mediaKind = String(root.dataset.mediaKind || "video").trim();
        var mediaKindLabel = String(root.dataset.mediaKindLabel || "媒体").trim();
        var rustfsEnabled = String(root.dataset.rustfsEnabled || "").toLowerCase() === "true";
        var allowedCsv = String(root.dataset.allowedExtensions || "").trim();
        var allowedExtensions = allowedCsv
            ? allowedCsv.split(",").map(function (item) {
                return item.trim().toLowerCase();
            }).filter(Boolean)
            : [];
        var maxFileBytes = Number(root.dataset.maxFileBytes || 0);
        var maxFileLabel = String(root.dataset.maxFileLabel || "").trim();
        var defaultPartSize = Number(root.dataset.partSizeBytes || DEFAULT_PART_SIZE) || DEFAULT_PART_SIZE;
        var initUrl = String(root.dataset.initUrl || "").trim();
        var uploadApiBase = ensureTrailingSlash(root.dataset.uploadApiBase || "/admin/media-library/uploads/");
        var subtitleUrlTemplate = String(root.dataset.subtitleUrlTemplate || "").trim();
        var snippetListUrl = String(root.dataset.snippetListUrl || "").trim();

        var titleInput = root.querySelector("[data-ml-title]");
        var fileInput = root.querySelector("[data-ml-file]");
        var partSizeLabelEl = root.querySelector("[data-ml-part-size-label]");
        var startBtn = root.querySelector("[data-ml-start]");
        var pauseBtn = root.querySelector("[data-ml-pause]");
        var abortBtn = root.querySelector("[data-ml-abort]");
        var resetBtn = root.querySelector("[data-ml-reset]");

        var summaryBox = root.querySelector("[data-ml-file-summary]");
        var fileNameEl = root.querySelector("[data-ml-file-name]");
        var fileSizeEl = root.querySelector("[data-ml-file-size]");
        var fingerprintEl = root.querySelector("[data-ml-file-fingerprint]");
        var resumeHintEl = root.querySelector("[data-ml-resume-hint]");

        var progressBar = root.querySelector("[data-ml-progress-bar]");
        var percentEl = root.querySelector("[data-ml-percent]");
        var partsEl = root.querySelector("[data-ml-parts]");
        var bytesEl = root.querySelector("[data-ml-bytes]");
        var speedEl = root.querySelector("[data-ml-speed]");
        var statusEl = root.querySelector("[data-ml-status]");
        var errorBox = root.querySelector("[data-ml-error]");
        var errorTextEl = root.querySelector("[data-ml-error-text]");

        var doneCard = root.querySelector("[data-ml-done]");
        var doneTitleEl = root.querySelector("[data-ml-done-title]");
        var doneSizeEl = root.querySelector("[data-ml-done-size]");
        var doneGatewayEl = root.querySelector("[data-ml-done-gateway]");
        var faststartHintEl = root.querySelector("[data-ml-faststart-hint]");
        var doneSubtitlesLink = root.querySelector("[data-ml-done-subtitles]");
        var doneEditLink = root.querySelector("[data-ml-done-edit]");

        if (partSizeLabelEl) {
            partSizeLabelEl.textContent = formatBytes(defaultPartSize);
        }

        var state = {
            selectionEpoch: 0,
            file: null,
            fileValid: false,
            fingerprint: "",
            storageKey: "",
            idempotencyKey: generateIdempotencyKey(),
            sessionId: "",
            sessionVerified: false,
            partSize: defaultPartSize,
            totalParts: 0,
            uploadedParts: new Set(),
            isUploading: false,
            isFinalizing: false,
            pauseRequested: false,
            abortRequested: false,
            abortController: null,
            runStartMs: 0,
            runUploadedBytes: 0
        };

        function setStatus(text) {
            if (statusEl) {
                statusEl.textContent = String(text || "");
            }
        }

        function showError(text) {
            if (errorTextEl) {
                errorTextEl.textContent = String(text || "");
            }
            if (errorBox) {
                errorBox.hidden = false;
            }
        }

        function clearError() {
            if (errorTextEl) {
                errorTextEl.textContent = "";
            }
            if (errorBox) {
                errorBox.hidden = true;
            }
        }

        function updateButtons() {
            var busy = state.isUploading || state.isFinalizing;
            if (titleInput) {
                titleInput.disabled = !rustfsEnabled || busy;
            }
            if (fileInput) {
                fileInput.disabled = !rustfsEnabled || busy;
            }
            if (startBtn) {
                startBtn.disabled = !rustfsEnabled || busy || !state.file || !state.fileValid;
            }
            if (pauseBtn) {
                pauseBtn.disabled = !rustfsEnabled || !state.isUploading;
            }
            if (abortBtn) {
                abortBtn.disabled = !rustfsEnabled || state.isFinalizing || !state.sessionId;
            }
        }

        function renderProgress(speedBps) {
            var fileSize = state.file ? state.file.size : 0;
            var totalParts = state.totalParts || 0;
            var doneParts = state.uploadedParts.size;
            var doneBytes = fileSize > 0 && totalParts > 0
                ? computeUploadedBytes(fileSize, state.partSize, totalParts, state.uploadedParts)
                : 0;
            var pct = fileSize > 0 ? Math.min(100, (doneBytes / fileSize) * 100) : 0;

            if (progressBar) {
                progressBar.value = pct;
            }
            if (percentEl) {
                percentEl.textContent = pct.toFixed(1) + "%";
            }
            if (partsEl) {
                partsEl.textContent = String(doneParts) + " / " + String(totalParts);
            }
            if (bytesEl) {
                bytesEl.textContent = formatBytes(doneBytes) + " / " + formatBytes(fileSize);
            }
            if (speedEl) {
                speedEl.textContent = formatSpeed(speedBps || 0);
            }
        }

        function buildSessionUrl(sessionId, suffix) {
            return uploadApiBase + encodeURIComponent(sessionId) + "/" + suffix;
        }

        function validateSelectedFile(file) {
            if (!file) {
                return { ok: false, error: "" };
            }
            if (file.size <= 0) {
                return { ok: false, error: "所选文件为空（0 字节），无法发起分片上传。" };
            }
            if (allowedExtensions.length > 0) {
                var ext = getExtension(file.name);
                if (!ext || allowedExtensions.indexOf(ext) === -1) {
                    return {
                        ok: false,
                        error: "不支持的文件扩展名「" + (ext || "无扩展名") + "」，仅允许：" + allowedCsv
                    };
                }
            }
            if (maxFileBytes > 0 && file.size > maxFileBytes) {
                var limitLabel = maxFileLabel || formatBytes(maxFileBytes);
                return {
                    ok: false,
                    error: "文件大小（" + formatBytes(file.size) + "）超过当前单文件上限（" + limitLabel + "）。"
                };
            }
            return { ok: true, error: "" };
        }

        function resetState(clearTitle) {
            state.selectionEpoch += 1;
            state.file = null;
            state.fileValid = false;
            state.fingerprint = "";
            state.storageKey = "";
            state.idempotencyKey = generateIdempotencyKey();
            state.sessionId = "";
            state.sessionVerified = false;
            state.partSize = defaultPartSize;
            state.totalParts = 0;
            state.uploadedParts = new Set();
            state.isUploading = false;
            state.isFinalizing = false;
            state.pauseRequested = false;
            state.abortRequested = false;
            state.abortController = null;
            state.runStartMs = 0;
            state.runUploadedBytes = 0;

            if (clearTitle && titleInput) {
                titleInput.value = "";
            }
            if (fileInput) {
                fileInput.value = "";
            }
            if (summaryBox) {
                summaryBox.hidden = true;
            }
            if (resumeHintEl) {
                resumeHintEl.hidden = true;
                resumeHintEl.textContent = "";
            }
            if (doneCard) {
                doneCard.hidden = true;
            }
            if (faststartHintEl) {
                faststartHintEl.hidden = true;
            }
            clearError();
            renderProgress(0);
            updateButtons();
        }

        async function probeResumableSession(epoch) {
            var savedSessionId = readSavedSessionId(state.storageKey);
            if (!savedSessionId) {
                setStatus("已就绪，点击「开始 / 继续上传」开始分片传输。");
                return;
            }

            setStatus("正在核对本地断点续传进度...");
            try {
                var response = await window.fetch(buildSessionUrl(savedSessionId, "status/"), {
                    method: "GET",
                    credentials: "same-origin",
                    headers: {
                        Accept: "application/json"
                    }
                });
                if (epoch !== state.selectionEpoch) return;

                var data = await safeParseJson(response);
                if (!response.ok || !data || data.ok === false || !Array.isArray(data.uploaded_parts)) {
                    removeSavedSessionId(state.storageKey);
                    setStatus("本地断点会话已失效，点击「开始 / 继续上传」将创建新会话。");
                    updateButtons();
                    return;
                }

                var sessionStatus = String(data.state || data.status || "").toLowerCase();
                if (TERMINAL_SESSION_STATUSES[sessionStatus]) {
                    removeSavedSessionId(state.storageKey);
                    setStatus("上次上传会话已结束，点击「开始 / 继续上传」将创建新会话。");
                    updateButtons();
                    return;
                }

                if (
                    (data.media_type && String(data.media_type).toLowerCase() !== mediaKind) ||
                    (typeof data.expected_size === "number" && data.expected_size !== state.file.size)
                ) {
                    removeSavedSessionId(state.storageKey);
                    setStatus("本地记录与当前文件不匹配，点击「开始 / 继续上传」将创建新会话。");
                    updateButtons();
                    return;
                }

                state.sessionId = savedSessionId;
                state.sessionVerified = true;
                state.partSize = Number(data.part_size) || defaultPartSize;
                state.totalParts = Number(data.total_parts) || Math.ceil(state.file.size / state.partSize);
                state.uploadedParts = new Set(
                    data.uploaded_parts.map(Number).filter(function (num) {
                        return Number.isInteger(num) && num >= 1 && num <= state.totalParts;
                    })
                );
                renderProgress(0);
                if (resumeHintEl) {
                    resumeHintEl.textContent =
                        "检测到可续传断点：已完成 " +
                        String(state.uploadedParts.size) +
                        " / " +
                        String(state.totalParts) +
                        " 个分片，点击「开始 / 继续上传」将跳过已传分片继续。";
                    resumeHintEl.hidden = false;
                }
                setStatus("已恢复本地断点会话，可点击「开始 / 继续上传」继续传输。");
                updateButtons();
            } catch (_err) {
                if (epoch !== state.selectionEpoch) return;
                setStatus("核对断点会话失败，点击「开始 / 继续上传」将由服务端校验断点。");
                updateButtons();
            }
        }

        async function handleFileChange() {
            var file = fileInput && fileInput.files ? fileInput.files[0] : null;
            state.selectionEpoch += 1;
            var epoch = state.selectionEpoch;

            state.file = file || null;
            state.fileValid = false;
            state.fingerprint = "";
            state.storageKey = "";
            state.idempotencyKey = generateIdempotencyKey();
            state.sessionId = "";
            state.sessionVerified = false;
            state.partSize = defaultPartSize;
            state.totalParts = 0;
            state.uploadedParts = new Set();
            clearError();
            if (doneCard) {
                doneCard.hidden = true;
            }
            if (resumeHintEl) {
                resumeHintEl.hidden = true;
                resumeHintEl.textContent = "";
            }

            if (!file) {
                if (summaryBox) summaryBox.hidden = true;
                renderProgress(0);
                setStatus("请选择要上传的" + mediaKindLabel + "文件，支持刷新页面后从断点继续上传。");
                updateButtons();
                return;
            }

            if (titleInput && !titleInput.value.trim()) {
                titleInput.value = stripExtension(file.name);
            }

            if (summaryBox) summaryBox.hidden = false;
            if (fileNameEl) fileNameEl.textContent = file.name;
            if (fileSizeEl) fileSizeEl.textContent = formatBytes(file.size);
            if (fingerprintEl) fingerprintEl.textContent = "正在计算快速采样指纹...";

            var check = validateSelectedFile(file);
            if (!check.ok) {
                if (fingerprintEl) fingerprintEl.textContent = "未计算（文件校验未通过）";
                showError(check.error);
                setStatus("文件校验未通过，请重新选择符合要求的文件。");
                renderProgress(0);
                updateButtons();
                return;
            }

            state.fileValid = true;
            state.totalParts = Math.ceil(file.size / state.partSize);
            renderProgress(0);
            setStatus("正在计算文件采样指纹...");
            updateButtons();

            try {
                var fp = await computeSamplingFingerprint(file);
                if (epoch !== state.selectionEpoch) return;
                state.fingerprint = fp;
                state.storageKey = STORAGE_PREFIX + mediaKind + ":" + fp;
                if (fingerprintEl) {
                    fingerprintEl.textContent = fp;
                }
                await probeResumableSession(epoch);
            } catch (_err) {
                if (epoch !== state.selectionEpoch) return;
                if (fingerprintEl) {
                    fingerprintEl.textContent = "计算失败";
                }
                showError("读取文件采样指纹失败，请确认文件可读后重试。");
                state.fileValid = false;
                updateButtons();
            }
        }

        async function ensureUploadSession(title) {
            if (state.sessionId && state.sessionVerified) {
                return true;
            }

            setStatus("正在初始化分片上传会话并预留配额...");
            var response = await window.fetch(initUrl, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    Accept: "application/json",
                    "X-CSRFToken": getCsrfToken(root)
                },
                body: JSON.stringify({
                    media_type: mediaKind,
                    title: title,
                    original_name: state.file.name,
                    expected_size: state.file.size,
                    fingerprint: state.fingerprint,
                    idempotency_key: state.idempotencyKey
                })
            });

            var data = await safeParseJson(response);
            if (!response.ok || !data || data.ok === false || !data.session_id) {
                throw new Error(extractErrorMessage(response, data, "初始化分片上传会话失败"));
            }

            state.sessionId = String(data.session_id);
            state.sessionVerified = true;
            state.partSize = Number(data.part_size) || defaultPartSize;
            state.totalParts = Number(data.total_parts) || Math.ceil(state.file.size / state.partSize);
            state.uploadedParts = new Set(
                (Array.isArray(data.uploaded_parts) ? data.uploaded_parts : [])
                    .map(Number)
                    .filter(function (num) {
                        return Number.isInteger(num) && num >= 1 && num <= state.totalParts;
                    })
            );

            if (state.storageKey) {
                writeSavedSessionId(state.storageKey, state.sessionId, state.file);
            }

            if (data.resumed && resumeHintEl) {
                resumeHintEl.textContent =
                    "服务端已匹配未完成会话，跳过已传 " +
                    String(state.uploadedParts.size) +
                    " / " +
                    String(state.totalParts) +
                    " 个分片。";
                resumeHintEl.hidden = false;
            }

            renderProgress(0);
            updateButtons();
            return true;
        }

        async function uploadSinglePartWithRetry(partNumber) {
            var start = (partNumber - 1) * state.partSize;
            var end = Math.min(state.file.size, start + state.partSize);
            var chunkBlob = state.file.slice(start, end);
            var partUrl = buildSessionUrl(state.sessionId, "part/" + String(partNumber) + "/");

            for (var attempt = 0; attempt <= MAX_PART_RETRIES; attempt += 1) {
                if (state.pauseRequested || state.abortRequested) {
                    var cancelledErr = new Error("Aborted");
                    cancelledErr.name = "AbortError";
                    throw cancelledErr;
                }

                try {
                    var response = await window.fetch(partUrl, {
                        method: "PUT",
                        credentials: "same-origin",
                        signal: state.abortController.signal,
                        headers: {
                            "Content-Type": "application/octet-stream",
                            Accept: "application/json",
                            "X-CSRFToken": getCsrfToken(root)
                        },
                        body: chunkBlob
                    });

                    var data = await safeParseJson(response);
                    if (response.ok && (!data || data.ok !== false)) {
                        return end - start;
                    }

                    var status = response.status;
                    var shouldRetry = (status === 429 || (status >= 500 && status <= 599)) &&
                        attempt < MAX_PART_RETRIES;
                    if (shouldRetry) {
                        var delayMs = RETRY_DELAYS_MS[attempt] || 4000;
                        setStatus(
                            "分片 " +
                            String(partNumber) +
                            " / " +
                            String(state.totalParts) +
                            " 上传波动（HTTP " +
                            String(status) +
                            "），" +
                            String(delayMs / 1000) +
                            " 秒后自动重试..."
                        );
                        await sleepWithSignal(delayMs, state.abortController.signal);
                        continue;
                    }

                    var err = new Error(
                        extractErrorMessage(
                            response,
                            data,
                            "分片 " + String(partNumber) + " 上传失败"
                        )
                    );
                    err.httpStatus = status;
                    throw err;
                } catch (err) {
                    if (err && err.name === "AbortError") {
                        throw err;
                    }
                    if (err && typeof err.httpStatus === "number") {
                        throw err;
                    }
                    if (attempt < MAX_PART_RETRIES) {
                        var netDelayMs = RETRY_DELAYS_MS[attempt] || 4000;
                        setStatus(
                            "分片 " +
                            String(partNumber) +
                            " / " +
                            String(state.totalParts) +
                            " 网络连接异常，" +
                            String(netDelayMs / 1000) +
                            " 秒后进行第 " +
                            String(attempt + 1) +
                            " 次重试..."
                        );
                        await sleepWithSignal(netDelayMs, state.abortController.signal);
                        continue;
                    }
                    throw new Error("网络异常，分片 " + String(partNumber) + " 重试 " + String(MAX_PART_RETRIES) + " 次后仍失败。");
                }
            }
            return 0;
        }

        function populateDoneCard(data, fallbackTitle) {
            if (doneTitleEl) {
                doneTitleEl.textContent = String((data && data.title) || fallbackTitle || "");
            }
            if (doneSizeEl) {
                doneSizeEl.textContent = formatBytes((data && data.file_size) || (state.file ? state.file.size : 0));
            }
            var gatewayUrl = (data && data.gateway_url) || "";
            if (!gatewayUrl && data && data.asset_public_id) {
                gatewayUrl = "/media-gateway/" + encodeURIComponent(mediaKind) + "/" + encodeURIComponent(String(data.asset_public_id)) + "/";
            }
            if (doneGatewayEl) {
                doneGatewayEl.textContent = gatewayUrl || "—";
            }

            var subtitleUrl = (data && data.subtitle_url) || "";
            if (!subtitleUrl && subtitleUrlTemplate && data && data.asset_pk) {
                subtitleUrl = subtitleUrlTemplate.replace("/0/", "/" + encodeURIComponent(String(data.asset_pk)) + "/");
            }
            if (doneSubtitlesLink) {
                if (isSafeRelativeOrSameOriginUrl(subtitleUrl)) {
                    doneSubtitlesLink.href = subtitleUrl;
                    doneSubtitlesLink.hidden = false;
                } else {
                    doneSubtitlesLink.hidden = true;
                }
            }

            var editUrl = (data && data.edit_url) || snippetListUrl;
            if (doneEditLink) {
                doneEditLink.href = isSafeRelativeOrSameOriginUrl(editUrl) ? editUrl : "#";
            }

            if (faststartHintEl) {
                faststartHintEl.hidden = !(data && data.faststart_hint === true);
            }
            if (doneCard) {
                doneCard.hidden = false;
            }
        }

        async function completeUpload(title) {
            state.isFinalizing = true;
            updateButtons();
            setStatus("所有分片已上传完成，正在合并对象存储文件并校验入库...");

            var response = await window.fetch(buildSessionUrl(state.sessionId, "complete/"), {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    Accept: "application/json",
                    "X-CSRFToken": getCsrfToken(root)
                },
                body: JSON.stringify({})
            });

            var data = await safeParseJson(response);
            if (!response.ok || !data || data.ok === false) {
                throw new Error(extractErrorMessage(response, data, "完成分片合并失败"));
            }

            removeSavedSessionId(state.storageKey);
            state.sessionId = "";
            state.sessionVerified = false;
            if (resumeHintEl) {
                resumeHintEl.hidden = true;
                resumeHintEl.textContent = "";
            }
            renderProgress(0);
            setStatus("上传完成并已成功入库。");
            populateDoneCard(data, title);
        }

        async function handleStartClick() {
            if (!rustfsEnabled || state.isUploading || state.isFinalizing) {
                return;
            }
            clearError();

            if (!state.file || !state.fileValid) {
                showError("请先选择一个符合格式与大小要求的" + mediaKindLabel + "文件。");
                return;
            }

            var title = titleInput ? titleInput.value.trim() : "";
            if (!title) {
                title = stripExtension(state.file.name);
                if (titleInput) {
                    titleInput.value = title;
                }
            }
            if (!title) {
                showError("请填写资产标题后再开始上传。");
                if (titleInput) titleInput.focus();
                return;
            }

            if (doneCard) {
                doneCard.hidden = true;
            }

            state.isUploading = true;
            state.pauseRequested = false;
            state.abortRequested = false;
            state.abortController = new window.AbortController();
            state.runStartMs = Date.now();
            state.runUploadedBytes = 0;
            updateButtons();

            try {
                if (!state.fingerprint) {
                    setStatus("正在计算文件采样指纹...");
                    state.fingerprint = await computeSamplingFingerprint(state.file);
                    state.storageKey = STORAGE_PREFIX + mediaKind + ":" + state.fingerprint;
                    if (fingerprintEl) fingerprintEl.textContent = state.fingerprint;
                }

                await ensureUploadSession(title);

                for (var partNumber = 1; partNumber <= state.totalParts; partNumber += 1) {
                    if (state.pauseRequested || state.abortRequested) {
                        break;
                    }
                    if (state.uploadedParts.has(partNumber)) {
                        continue;
                    }

                    setStatus(
                        "正在上传分片 " +
                        String(partNumber) +
                        " / " +
                        String(state.totalParts) +
                        "..."
                    );
                    var partBytes = await uploadSinglePartWithRetry(partNumber);
                    state.uploadedParts.add(partNumber);
                    state.runUploadedBytes += partBytes;

                    var elapsedSec = Math.max(0.1, (Date.now() - state.runStartMs) / 1000);
                    renderProgress(state.runUploadedBytes / elapsedSec);
                }

                if (state.pauseRequested || state.abortRequested) {
                    return;
                }

                state.isUploading = false;
                await completeUpload(title);
            } catch (err) {
                if (err && err.name === "AbortError") {
                    if (state.pauseRequested) {
                        setStatus("已暂停上传，当前进度已保留，可随时点击「开始 / 继续上传」继续。");
                    }
                    return;
                }
                if (err && (err.httpStatus === 404 || err.httpStatus === 410)) {
                    removeSavedSessionId(state.storageKey);
                    state.sessionId = "";
                    state.sessionVerified = false;
                }
                showError((err && err.message) || "上传过程中发生未知错误，请稍后重试。");
                setStatus("上传已停止，请查看上方错误提示。");
            } finally {
                state.isUploading = false;
                state.isFinalizing = false;
                state.abortController = null;
                updateButtons();
            }
        }

        function handlePauseClick() {
            if (!state.isUploading || state.isFinalizing) {
                return;
            }
            state.pauseRequested = true;
            if (state.abortController) {
                state.abortController.abort();
            }
            setStatus("正在暂停当前分片...");
            updateButtons();
        }

        async function handleAbortClick() {
            if (!state.sessionId || state.isFinalizing) {
                return;
            }
            clearError();
            state.abortRequested = true;
            state.pauseRequested = false;
            if (state.abortController) {
                state.abortController.abort();
            }

            var targetSessionId = state.sessionId;
            var targetStorageKey = state.storageKey;
            state.isFinalizing = true;
            updateButtons();
            setStatus("正在取消上传并释放预留存储配额...");

            try {
                var response = await window.fetch(buildSessionUrl(targetSessionId, "abort/"), {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Content-Type": "application/json",
                        Accept: "application/json",
                        "X-CSRFToken": getCsrfToken(root)
                    },
                    body: JSON.stringify({})
                });
                var data = await safeParseJson(response);
                if (!response.ok && response.status !== 404 && response.status !== 410) {
                    throw new Error(extractErrorMessage(response, data, "取消会话失败"));
                }

                removeSavedSessionId(targetStorageKey);
                resetState(true);
                setStatus("已取消上传并释放预留配额。");
            } catch (err) {
                state.isFinalizing = false;
                showError((err && err.message) || "取消上传失败，请稍后重试。");
                setStatus("取消请求未能完成，请查看错误提示。");
                updateButtons();
            }
        }

        if (fileInput) {
            fileInput.addEventListener("change", handleFileChange);
        }
        if (startBtn) {
            startBtn.addEventListener("click", handleStartClick);
        }
        if (pauseBtn) {
            pauseBtn.addEventListener("click", handlePauseClick);
        }
        if (abortBtn) {
            abortBtn.addEventListener("click", handleAbortClick);
        }
        if (resetBtn) {
            resetBtn.addEventListener("click", function () {
                resetState(true);
                setStatus("请选择下一个要上传的" + mediaKindLabel + "文件。");
            });
        }

        updateButtons();
    }

    document.addEventListener("DOMContentLoaded", function () {
        var uploaders = document.querySelectorAll("[data-ml-uploader]");
        uploaders.forEach(initResumableUploader);
    });
})(window, document);
