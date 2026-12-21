// myblog /api/markdown-import/ 全链路 GM_xmlhttpRequest 客户端
// 安全边界：Authorization: Bearer 仅发送给经校验的 siteUrl origin，绝不发给第三方抓图域名。

function normalizeSiteOrigin(rawUrl) {
    const text = String(rawUrl || '').trim().replace(/\/+$/, '');
    if (!text) throw new Error('站点地址不能为空');
    const url = new URL(/^[a-z][a-z\d+.-]*:\/\//i.test(text) ? text : `https://${text}`);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
        throw new Error('站点地址只支持 http:// 或 https://，不能包含用户名密码');
    }
    return url.origin;
}

function gmHttpRequest({ url, method = 'GET', headers = {}, data = undefined, responseType = 'text', timeout = 30000 }) {
    const xhrFn = typeof GM_xmlhttpRequest === 'function'
        ? GM_xmlhttpRequest
        : (typeof GM !== 'undefined' && typeof GM.xmlHttpRequest === 'function' ? GM.xmlHttpRequest.bind(GM) : null);
    if (!xhrFn) {
        return Promise.reject(new Error('当前环境缺少 GM_xmlhttpRequest（请通过 AdGuard、Tampermonkey 或脚本猫运行）'));
    }
    return new Promise((resolve, reject) => {
        const opts = {
            method,
            url,
            headers,
            data,
            timeout,
            anonymous: true,
            withCredentials: false,
            onload: (res) => resolve(res),
            onerror: (res) => {
                // AdGuard 等管理器在 HTTP 4xx/5xx 时可能走 onerror 而非 onload，若带有效状态码则交回上层解析真实业务报错
                if (res && typeof res.status === 'number' && res.status > 0) {
                    return resolve(res);
                }
                reject(new Error('网络请求失败，请检查博客地址与网络连通性'));
            },
            ontimeout: () => reject(new Error('网络请求超时，请稍后重试')),
        };
        if (responseType && responseType !== 'text') {
            opts.responseType = responseType;
        }
        xhrFn(opts);
    });
}

function _uint8ToBase64(uint8) {
    const chunkSize = 0x8000;
    const parts = [];
    for (let i = 0; i < uint8.length; i += chunkSize) {
        parts.push(String.fromCharCode.apply(null, uint8.subarray(i, i + chunkSize)));
    }
    return btoa(parts.join(''));
}

function _detectImageExtFromBytes(uint8, contentType, fallbackExt) {
    if (uint8.length >= 8 && uint8[0] === 0x89 && uint8[1] === 0x50 && uint8[2] === 0x4e && uint8[3] === 0x47) return 'png';
    if (uint8.length >= 3 && uint8[0] === 0xff && uint8[1] === 0xd8 && uint8[2] === 0xff) return 'jpg';
    if (uint8.length >= 6 && uint8[0] === 0x47 && uint8[1] === 0x49 && uint8[2] === 0x46) return 'gif';
    if (uint8.length >= 12 && uint8[0] === 0x52 && uint8[1] === 0x49 && uint8[8] === 0x57 && uint8[9] === 0x45) return 'webp';
    const ct = String(contentType || '').toLowerCase();
    if (ct.includes('png')) return 'png';
    if (ct.includes('jpeg') || ct.includes('jpg')) return 'jpg';
    if (ct.includes('webp')) return 'webp';
    if (ct.includes('gif')) return 'gif';
    return fallbackExt || 'png';
}

function _mimeForExt(ext) {
    const map = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif', bmp: 'image/bmp', avif: 'image/avif' };
    return map[String(ext || '').toLowerCase()] || 'application/octet-stream';
}

class MyblogImportApiClient {
    constructor(siteUrl, token = '') {
        this.origin = normalizeSiteOrigin(siteUrl);
        this.token = String(token || '').trim();
    }

    _endpoint(path) {
        const clean = String(path || '').replace(/^\/+/, '');
        const full = new URL(`/api/markdown-import/${clean}`, `${this.origin}/`);
        if (full.origin !== this.origin) throw new Error('目标接口发生跨域偏移，已拦截');
        return full.href;
    }

    async _requestJson(path, { method = 'GET', jsonBody = null, formData = null, extraHeaders = {}, requireAuth = true, timeout = 30000 } = {}) {
        const headers = { Accept: 'application/json', ...extraHeaders };
        if (requireAuth) {
            if (!this.token) throw new Error('尚未连接站点或缺少导入令牌');
            headers.Authorization = `Bearer ${this.token}`;
        }
        let data;
        if (formData) {
            data = formData;
        } else if (jsonBody !== null && jsonBody !== undefined) {
            headers['Content-Type'] = 'application/json';
            data = JSON.stringify(jsonBody);
        }
        const res = await gmHttpRequest({ url: this._endpoint(path), method, headers, data, timeout });
        let payload = null;
        try {
            payload = JSON.parse(res.responseText || '{}');
        } catch (_err) {
            const snippet = String(res.responseText || '').replace(/\s+/g, ' ').trim().slice(0, 90);
            throw new Error(`接口返回非 JSON 响应（HTTP ${res.status}${snippet ? `: ${snippet}` : ''}）`);
        }
        if (res.status < 200 || res.status >= 300) {
            const code = payload?.code || `http_${res.status}`;
            const msg = payload?.message || `请求失败（HTTP ${res.status}）`;
            const err = new Error(`[${res.status} ${code}] ${msg}`);
            err.status = res.status;
            err.code = code;
            throw err;
        }
        return payload;
    }

    async exchangePairCode(pairCode, clientName = '浏览器油猴导入助手') {
        const res = await this._requestJson('pair/exchange/', {
            method: 'POST',
            jsonBody: { pair_code: String(pairCode || '').trim(), client_name: clientName },
            requireAuth: false,
        });
        this.token = res.token;
        return res;
    }

    async fetchCatalog({
        typeKey = '',
        q = '',
        containersOnly = true,
        limit = 100,
        offset = 0,
        mode = '',
        includeChildTypes = true,
    } = {}) {
        const params = new URLSearchParams();
        params.set('limit', String(limit));
        params.set('offset', String(offset));
        params.set('containers_only', containersOnly ? '1' : '0');
        if (typeKey) params.set('type_key', typeKey);
        if (q && q.trim()) params.set('q', q.trim());
        const cleanMode = String(mode || '').trim();
        if (cleanMode) params.set('mode', cleanMode);
        if (includeChildTypes === false) params.set('include_child_types', '0');
        return this._requestJson(`catalog/?${params.toString()}`);
    }

    async fetchAiTemplates() {
        try {
            return await this._requestJson('ai/templates/');
        } catch (err) {
            return { provider_enabled: false, templates: [], limits: {}, error: err?.message || '无法拉取 AI 模板' };
        }
    }

    async aiSuggest({
        typeKey,
        parentId,
        sourceName,
        markdown,
        existingTitle = '',
        existingTags = [],
        allowNewTags = true,
        templateKey = '',
        userInstruction = '',
    }) {
        const body = {
            type_key: typeKey,
            parent_id: Number(parentId),
            source_name: sourceName,
            markdown,
            existing_title: existingTitle,
            existing_tags: Array.isArray(existingTags) ? existingTags : [],
            allow_external_processing: true,
            allow_new_tags: Boolean(allowNewTags),
        };
        if (templateKey) body.template_key = templateKey;
        if (userInstruction) body.user_instruction = userInstruction.slice(0, 300);
        // 服务端元数据生成（含博客长文简介重写）最长预算 45s，前端放宽至 65s 避免提前抢跑超时
        return this._requestJson('ai/suggest/', { method: 'POST', jsonBody: body, timeout: 65000 });
    }

    async preflight({ typeKey, parentId, sourceName, markdown, assets, edits }) {
        return this._requestJson('preflight/', {
            method: 'POST',
            jsonBody: {
                type_key: typeKey,
                parent_id: Number(parentId),
                source_name: sourceName,
                markdown,
                assets,
                edits,
            },
        });
    }

    async createJob({ planToken, typeKey, parentId, sourceName, markdown, assets, edits, idempotencyKey }) {
        return this._requestJson('jobs/', {
            method: 'POST',
            extraHeaders: { 'Idempotency-Key': idempotencyKey },
            jsonBody: {
                plan_token: planToken,
                type_key: typeKey,
                parent_id: Number(parentId),
                source_name: sourceName,
                markdown,
                assets,
                edits,
            },
        });
    }

    async uploadAsset(jobId, asset, onChunkProgress = null) {
        // 24 KiB 原始字节分片（约 32 KiB Base64 JSON），彻底规避 AdGuard GM_xmlhttpRequest 既不支持 FormData
        // 又限制单次请求体（~64 KiB）的问题，同时在服务端完成精确大小与 SHA-256 校验。
        const CHUNK_BYTES = 24 * 1024;
        const bytes = asset.bytes instanceof Uint8Array ? asset.bytes : new Uint8Array(asset.bytes || []);
        const totalChunks = Math.max(1, Math.ceil(bytes.byteLength / CHUNK_BYTES));
        let lastResp = null;
        for (let idx = 0; idx < totalChunks; idx += 1) {
            const offset = idx * CHUNK_BYTES;
            const slice = bytes.subarray(offset, Math.min(offset + CHUNK_BYTES, bytes.byteLength));
            lastResp = await this._requestJson(`jobs/${jobId}/assets/`, {
                method: 'POST',
                jsonBody: {
                    asset_key: asset.asset_key,
                    filename: asset.filename,
                    content_type: asset.content_type || 'application/octet-stream',
                    chunk_index: idx,
                    total_chunks: totalChunks,
                    chunk_offset: offset,
                    content_base64: _uint8ToBase64(slice),
                },
                timeout: 60000,
            });
            if (onChunkProgress) onChunkProgress(idx + 1, totalChunks);
        }
        return lastResp;
    }

    async commitJob(jobId) {
        return this._requestJson(`jobs/${jobId}/commit/`, { method: 'POST', jsonBody: {}, timeout: 60000 });
    }

    adminEditUrl(editPath) {
        return new URL(editPath, `${this.origin}/`).href;
    }
}

async function downloadRemoteImagesForImport(imageItems, { refererUrl, maxImageBytes = 10 * 1024 * 1024, onProgress = null } = {}) {
    // 仅发给图片源站并携带 Referer（绕过微信/知乎/CSDN 防盗链），绝不携带博客 Bearer Token
    const readyAssets = [];
    const failedMap = {};
    const warnings = [];
    const total = imageItems.length;

    for (let idx = 0; idx < total; idx += 1) {
        const item = imageItems[idx];
        if (onProgress) onProgress(idx + 1, total, item.filename);
        try {
            const res = await gmHttpRequest({
                url: item.remote_url,
                method: 'GET',
                headers: refererUrl ? { Referer: refererUrl } : {},
                responseType: 'arraybuffer',
                timeout: 20000,
            });
            if (res.status < 200 || res.status >= 300 || !res.response) {
                throw new Error(`HTTP ${res.status}`);
            }
            const buf = res.response instanceof ArrayBuffer ? res.response : new Uint8Array(res.response).buffer;
            const bytes = new Uint8Array(buf);
            if (bytes.byteLength <= 0) throw new Error('空文件');
            if (bytes.byteLength > maxImageBytes) {
                throw new Error(`单图超过 ${(maxImageBytes / (1024 * 1024)).toFixed(0)} MiB 上限`);
            }
            const ctMatch = String(res.responseHeaders || '').match(/content-type:\s*([^\r\n;]+)/i);
            const ext = _detectImageExtFromBytes(bytes, ctMatch ? ctMatch[1] : '', item.ext);
            const digest = await sha256Hex(bytes);
            const filename = item.filename.replace(/\.[^.]+$/, `.${ext}`);
            readyAssets.push({
                asset_key: item.asset_key,
                media_type: 'image',
                filename,
                size: bytes.byteLength,
                sha256: digest,
                content_type: _mimeForExt(ext),
                bytes,
                blob: new Blob([bytes], { type: _mimeForExt(ext) }),
            });
        } catch (err) {
            failedMap[item.asset_key] = item.remote_url;
            warnings.push(`图片 ${item.filename} 抓取失败（${err.message}），已保留原外链`);
        }
    }

    return { readyAssets, failedMap, warnings };
}
