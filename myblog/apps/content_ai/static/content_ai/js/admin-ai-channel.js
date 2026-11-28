/**
 * Wagtail 8.1 后台 AI 上游渠道管理 & 站点路由联动脚本 (admin-ai-channel.js)
 * 安全约束：严禁使用字符串 HTML 拼接渲染服务端或用户输入文本，全部使用 createElement + textContent。
 */
(function (window, document) {
    "use strict";

    function getCsrfToken(root) {
        var form = root ? root.closest("form") : null;
        var inp = (form && form.querySelector('input[name="csrfmiddlewaretoken"]')) ||
            document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (inp && inp.value) return inp.value;
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    function cleanModelName(raw) {
        return String(raw || "").replace(/[\x00-\x1f\x7f]/g, "").trim();
    }

    function dedupModels(items) {
        var out = [];
        var seen = new Set();
        (items || []).forEach(function (item) {
            var text = cleanModelName(item);
            if (!text) return;
            var key = text.toLowerCase();
            if (!seen.has(key)) {
                seen.add(key);
                out.push(text);
            }
        });
        return out;
    }

    function bindDeleteConfirms() {
        document.addEventListener("submit", function (ev) {
            var form = ev.target;
            if (!form || !form.getAttribute) return;
            var msg = form.getAttribute("data-ai-confirm");
            if (!msg) return;
            if (!window.confirm(msg)) {
                ev.preventDefault();
            }
        });
    }

    function initChannelEditor() {
        var root = document.querySelector("[data-ai-channel-editor]");
        if (!root) return;

        var hiddenInput = root.querySelector("input[data-ai-models-json]");
        var chipsBox = root.querySelector("[data-ai-chips-list]");
        var addInput = root.querySelector("[data-ai-model-add-input]");
        var addBtn = root.querySelector("[data-ai-model-add-btn]");
        var clearBtn = root.querySelector("[data-ai-model-clear-btn]");

        var discoveryBox = root.querySelector("[data-ai-discovery-box]");
        var fetchBtn = root.querySelector("[data-ai-fetch-models-btn]");
        var filterInput = root.querySelector("[data-ai-discovered-filter]");
        var fetchStatusEl = root.querySelector("[data-ai-fetch-status]");
        var discoveredListEl = root.querySelector("[data-ai-discovered-list]");
        var discoveredJsonEl = document.getElementById("content-ai-discovered-models");

        var probeBox = root.querySelector("[data-ai-probe-box]");
        var probeSelect = root.querySelector("[data-ai-probe-select]");
        var probeCustom = root.querySelector("[data-ai-probe-custom]");
        var probeBtn = root.querySelector("[data-ai-probe-btn]");
        var probeResultEl = root.querySelector("[data-ai-probe-result]");

        var enabledModels = [];
        if (hiddenInput && hiddenInput.value) {
            try {
                var parsed = JSON.parse(hiddenInput.value);
                if (Array.isArray(parsed)) {
                    enabledModels = dedupModels(parsed);
                }
            } catch (_e) {
                enabledModels = [];
            }
        }

        var discoveredModels = [];
        if (discoveredJsonEl && discoveredJsonEl.textContent) {
            try {
                var parsedDisc = JSON.parse(discoveredJsonEl.textContent);
                if (Array.isArray(parsedDisc)) {
                    discoveredModels = dedupModels(parsedDisc);
                }
            } catch (_e2) {
                discoveredModels = [];
            }
        }

        function isModelEnabled(name) {
            var target = cleanModelName(name).toLowerCase();
            return enabledModels.some(function (m) {
                return m.toLowerCase() === target;
            });
        }

        function syncHidden() {
            if (hiddenInput) {
                hiddenInput.value = JSON.stringify(enabledModels);
            }
        }

        function syncProbeOptions() {
            if (!probeSelect) return;
            var prev = probeSelect.value;
            var merged = dedupModels(enabledModels.concat(discoveredModels));
            while (probeSelect.firstChild) {
                probeSelect.removeChild(probeSelect.firstChild);
            }
            if (merged.length === 0) {
                var emptyOpt = document.createElement("option");
                emptyOpt.value = "";
                emptyOpt.textContent = "— 暂无候选模型，请在下方手动输入 —";
                probeSelect.appendChild(emptyOpt);
                return;
            }
            merged.forEach(function (name) {
                var opt = document.createElement("option");
                opt.value = name;
                opt.textContent = name;
                probeSelect.appendChild(opt);
            });
            if (prev && merged.indexOf(prev) !== -1) {
                probeSelect.value = prev;
            }
        }

        function renderChips() {
            if (!chipsBox) return;
            while (chipsBox.firstChild) {
                chipsBox.removeChild(chipsBox.firstChild);
            }
            if (enabledModels.length === 0) {
                var placeholder = document.createElement("span");
                placeholder.className = "cai-note";
                placeholder.textContent = "尚未添加启用模型。";
                chipsBox.appendChild(placeholder);
                syncHidden();
                syncProbeOptions();
                renderDiscovered();
                return;
            }
            enabledModels.forEach(function (modelName, idx) {
                var chip = document.createElement("span");
                chip.className = "cai-chip";

                var label = document.createElement("span");
                label.textContent = modelName;
                chip.appendChild(label);

                var rm = document.createElement("button");
                rm.type = "button";
                rm.className = "cai-chip-remove";
                rm.setAttribute("aria-label", "移除模型 " + modelName);
                rm.textContent = "×";
                rm.addEventListener("click", function () {
                    enabledModels.splice(idx, 1);
                    renderChips();
                });
                chip.appendChild(rm);
                chipsBox.appendChild(chip);
            });
            syncHidden();
            syncProbeOptions();
            renderDiscovered();
        }

        function addModel(name) {
            var clean = cleanModelName(name);
            if (!clean) return;
            if (!isModelEnabled(clean)) {
                enabledModels.push(clean);
                renderChips();
            }
        }

        function toggleModel(name) {
            var clean = cleanModelName(name);
            if (!clean) return;
            var low = clean.toLowerCase();
            var next = enabledModels.filter(function (m) {
                return m.toLowerCase() !== low;
            });
            if (next.length === enabledModels.length) {
                enabledModels.push(clean);
            } else {
                enabledModels = next;
            }
            renderChips();
        }

        function renderDiscovered() {
            if (!discoveredListEl) return;
            while (discoveredListEl.firstChild) {
                discoveredListEl.removeChild(discoveredListEl.firstChild);
            }
            var kw = filterInput ? cleanModelName(filterInput.value).toLowerCase() : "";
            var filtered = discoveredModels.filter(function (name) {
                return !kw || name.toLowerCase().indexOf(kw) !== -1;
            });
            if (filtered.length === 0) {
                var empty = document.createElement("div");
                empty.className = "cai-note";
                empty.textContent = discoveredModels.length === 0
                    ? "暂无缓存的上游模型列表。"
                    : "没有匹配当前关键词的模型。";
                discoveredListEl.appendChild(empty);
                return;
            }
            filtered.forEach(function (modelName) {
                var btn = document.createElement("button");
                btn.type = "button";
                var selected = isModelEnabled(modelName);
                btn.className = "cai-discovered-item" + (selected ? " is-selected" : "");
                btn.setAttribute("aria-pressed", selected ? "true" : "false");
                btn.title = selected ? "点击从启用列表中移除" : "点击加入启用列表";

                var nameSpan = document.createElement("span");
                nameSpan.className = "cai-discovered-name";
                nameSpan.textContent = modelName;
                btn.appendChild(nameSpan);

                var flagSpan = document.createElement("span");
                flagSpan.textContent = selected ? "已选" : "+";
                btn.appendChild(flagSpan);

                btn.addEventListener("click", function () {
                    toggleModel(modelName);
                });
                discoveredListEl.appendChild(btn);
            });
        }

        if (addBtn && addInput) {
            addBtn.addEventListener("click", function () {
                addModel(addInput.value);
                addInput.value = "";
                addInput.focus();
            });
            addInput.addEventListener("keydown", function (ev) {
                if (ev.key === "Enter") {
                    ev.preventDefault();
                    addModel(addInput.value);
                    addInput.value = "";
                }
            });
        }

        if (clearBtn) {
            clearBtn.addEventListener("click", function () {
                enabledModels = [];
                renderChips();
            });
        }

        if (filterInput) {
            filterInput.addEventListener("input", renderDiscovered);
        }

        if (fetchBtn && discoveryBox) {
            fetchBtn.addEventListener("click", function () {
                var fetchUrl = discoveryBox.getAttribute("data-fetch-url");
                if (!fetchUrl) return;
                fetchBtn.disabled = true;
                if (fetchStatusEl) {
                    fetchStatusEl.textContent = "正在从上游拉取模型列表…";
                }
                window.fetch(fetchUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "X-CSRFToken": getCsrfToken(root),
                        "Accept": "application/json"
                    }
                }).then(function (resp) {
                    return resp.json().then(function (data) {
                        return { ok: resp.ok, data: data };
                    });
                }).then(function (res) {
                    if (!res.ok || !res.data || !res.data.ok) {
                        var errMsg = (res.data && res.data.error) || "拉取上游模型失败。";
                        if (fetchStatusEl) fetchStatusEl.textContent = errMsg;
                        return;
                    }
                    discoveredModels = dedupModels(res.data.models || []);
                    if (fetchStatusEl) {
                        fetchStatusEl.textContent = res.data.message || ("已同步 " + discoveredModels.length + " 个模型。");
                    }
                    renderDiscovered();
                    syncProbeOptions();
                }).catch(function () {
                    if (fetchStatusEl) {
                        fetchStatusEl.textContent = "网络请求失败，请检查服务端连接或权限状态。";
                    }
                }).finally(function () {
                    fetchBtn.disabled = false;
                });
            });
        }

        if (probeBtn && probeBox) {
            probeBtn.addEventListener("click", function () {
                var testUrl = probeBox.getAttribute("data-test-url");
                if (!testUrl) return;
                var customVal = probeCustom ? cleanModelName(probeCustom.value) : "";
                var selectVal = probeSelect ? cleanModelName(probeSelect.value) : "";
                var modelName = customVal || selectVal;
                if (!modelName) {
                    if (probeResultEl) {
                        probeResultEl.className = "cai-probe-result is-error";
                        probeResultEl.textContent = "请先选择或输入一个待测试的模型名称。";
                    }
                    return;
                }
                probeBtn.disabled = true;
                if (probeResultEl) {
                    probeResultEl.className = "cai-probe-result";
                    probeResultEl.textContent = "正在发起真实最小连通性测试（max_output_tokens=16, store=False）…";
                }
                window.fetch(testUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRFToken": getCsrfToken(root),
                        "Accept": "application/json"
                    },
                    body: JSON.stringify({ model: modelName })
                }).then(function (resp) {
                    return resp.json().then(function (data) {
                        return { httpOk: resp.ok, data: data };
                    });
                }).then(function (res) {
                    var data = res.data || {};
                    if (!res.httpOk) {
                        if (probeResultEl) {
                            probeResultEl.className = "cai-probe-result is-error";
                            probeResultEl.textContent = data.error || "连通性测试请求被拒绝。";
                        }
                        return;
                    }
                    if (probeResultEl) {
                        probeResultEl.className = "cai-probe-result " + (data.ok ? "is-ok" : "is-error");
                        var latencyPart = data.latency_ms ? (" [" + data.latency_ms + " ms]") : "";
                        probeResultEl.textContent = (data.message || (data.ok ? "连通正常" : "测试失败")) + latencyPart;
                    }
                }).catch(function () {
                    if (probeResultEl) {
                        probeResultEl.className = "cai-probe-result is-error";
                        probeResultEl.textContent = "发起连通性测试失败，请检查网络连接。";
                    }
                }).finally(function () {
                    probeBtn.disabled = false;
                });
            });
        }

        renderChips();
    }

    function initRoutingCascade() {
        var root = document.querySelector("[data-ai-routing-form]");
        if (!root) return;
        var metaEl = document.getElementById("content-ai-channels-meta");
        var channelsMeta = {};
        if (metaEl && metaEl.textContent) {
            try {
                channelsMeta = JSON.parse(metaEl.textContent) || {};
            } catch (_e) {
                channelsMeta = {};
            }
        }

        ["text", "vision"].forEach(function (kind) {
            var channelSel = root.querySelector('select[data-ai-channel-select="' + kind + '"]');
            var cascadeSel = root.querySelector('select[data-ai-cascade-select="' + kind + '"]');
            var modelInp = root.querySelector('input[data-ai-model-input="' + kind + '"]');
            if (!channelSel || !cascadeSel || !modelInp) return;

            function rebuildOptions() {
                var chId = String(channelSel.value || "");
                var chInfo = channelsMeta[chId] || null;
                var models = chInfo && Array.isArray(chInfo.models) ? dedupModels(chInfo.models) : [];
                var currentVal = cleanModelName(modelInp.value);

                while (cascadeSel.firstChild) {
                    cascadeSel.removeChild(cascadeSel.firstChild);
                }

                var promptOpt = document.createElement("option");
                promptOpt.value = "";
                if (!chId) {
                    promptOpt.textContent = "— 请先在上方选择渠道 —";
                } else if (models.length === 0) {
                    promptOpt.textContent = "— 该渠道尚未预设模型（可在下方手动输入） —";
                } else {
                    promptOpt.textContent = "— 选择该渠道已启用模型（或手动输入） —";
                }
                cascadeSel.appendChild(promptOpt);

                models.forEach(function (m) {
                    var opt = document.createElement("option");
                    opt.value = m;
                    opt.textContent = m;
                    cascadeSel.appendChild(opt);
                });

                if (currentVal && models.indexOf(currentVal) !== -1) {
                    cascadeSel.value = currentVal;
                } else {
                    cascadeSel.value = "";
                }
            }

            channelSel.addEventListener("change", function () {
                rebuildOptions();
                var chId = String(channelSel.value || "");
                var chInfo = channelsMeta[chId] || null;
                var models = chInfo && Array.isArray(chInfo.models) ? dedupModels(chInfo.models) : [];
                var cur = cleanModelName(modelInp.value);
                if (models.length > 0 && (!cur || models.indexOf(cur) === -1)) {
                    modelInp.value = models[0];
                    cascadeSel.value = models[0];
                }
            });

            cascadeSel.addEventListener("change", function () {
                if (cascadeSel.value) {
                    modelInp.value = cascadeSel.value;
                }
            });

            modelInp.addEventListener("input", function () {
                var cur = cleanModelName(modelInp.value);
                var matched = Array.from(cascadeSel.options).some(function (opt) {
                    return opt.value === cur;
                });
                cascadeSel.value = matched ? cur : "";
            });

            rebuildOptions();
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        bindDeleteConfirms();
        initChannelEditor();
        initRoutingCascade();
    });
})(window, document);
