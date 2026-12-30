"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const PROJECT_ROOT = path.resolve(__dirname, "..", "..");
const TOKENS_CSS_REL = "myblog/static/css/themes/tokens.css";
const MYBLOG_CSS_REL = "myblog/static/css/myblog.css";
const DETAIL_LAYOUT_CSS_REL = "myblog/static/css/detail-layout.css";

const SKIP_DIRS = new Set(["vendor", "staticfiles", ".git", "node_modules"]);

const FROZEN_LAYERS = [
    "reset",
    "theme",
    "base",
    "components",
    "patterns",
    "pages",
    "utilities",
    "overrides",
];
const FROZEN_LAYER_SET = new Set(FROZEN_LAYERS);
const FROZEN_LAYER_STATEMENT = `@layer ${FROZEN_LAYERS.join(", ")};`;

const LEGACY_ALIASES = [
    "--primary-color",
    "--primary-hover",
    "--text-main",
    "--text-muted",
    "--bg-body",
    "--bg-card",
    "--border-color",
];

const LEGACY_ALIAS_ALLOWED_FILES = new Set([
    TOKENS_CSS_REL,
]);

const ADMIN_CSS_RATCHET = {
    "myblog/apps/analytics/static/analytics/css/analytics-admin.css": {
        hex: 6,
        important: 0,
        transitionAll: 0,
    },
    "myblog/apps/content_ai/static/content_ai/css/admin-content-ai.css": {
        hex: 0,
        important: 0,
        transitionAll: 0,
    },
    "myblog/apps/content_ai/static/content_ai/css/admin-content-suggestions.css": {
        hex: 0,
        important: 0,
        transitionAll: 0,
    },
    "myblog/apps/content_blocks/static/content_blocks/css/admin-split-editors.css": {
        hex: 120,
        important: 33,
        transitionAll: 0,
    },
    "myblog/apps/media_library/static/media_library/css/media-studio.css": {
        hex: 0,
        important: 2,
        transitionAll: 0,
    },
    "myblog/apps/media_library/static/media_library/css/resumable-upload.css": {
        hex: 0,
        important: 0,
        transitionAll: 0,
    },
    "myblog/static/css/admin-workbench.css": {
        hex: 66,
        important: 0,
        transitionAll: 0,
    },
};
const ADMIN_CSS_SET = new Set(Object.keys(ADMIN_CSS_RATCHET));

const FRONTEND_PALETTE_VAR_RATCHET = {
    "myblog/apps/content_blocks/static/content_blocks/css/stage-viewer.css": 2,
};

const FRONTEND_DATA_PALETTE_RATCHET = {
    "myblog/apps/guides/static/guides/css/guide.css": 3,
    "myblog/static/css/detail/author-card.css": 1,
    "myblog/static/css/detail/series.css": 3,
    "myblog/static/css/detail-layout.css": 13,
    "myblog/static/css/identity-auth.css": 2,
    "myblog/static/css/member-public-profile.css": 2,
    "myblog/static/css/myblog.css": 4,
    "myblog/static/css/pages/error.css": 2,
    "myblog/static/css/pages/home.css": 25,
    "myblog/static/css/pages/search.css": 4,
    "myblog/static/css/pages/tags.css": 3,
    "myblog/static/css/pages/timeline.css": 3,
    "myblog/static/css/patterns/listing.css": 13,
    "myblog/static/css/reading.css": 1,
};

const FRONTEND_IMPORTANT_RATCHET = {
    "myblog/apps/content_blocks/static/content_blocks/css/math.css": 1,
    "myblog/static/css/components/vendor-forms.css": 1,
    "myblog/static/comments/css/comments_widget.css": 1,
    "myblog/static/css/detail-layout.css": 2,
    "myblog/static/css/identity-auth.css": 1,
    "myblog/static/css/myblog.css": 3,
};

const DUPLICATE_SELECTOR_WHITELIST = new Set([
    ".author-heatmap-title",
    ".detail-breadcrumbs",
    ".detail-breadcrumbs a",
    ".detail-breadcrumbs a:hover",
    ".site-footer-container",
    ".site-nav-container",
    ".sr-only",
]);

const MONOLITH_BYTE_RATCHET = {
    [MYBLOG_CSS_REL]: 52187,
    [DETAIL_LAYOUT_CSS_REL]: 54565,
};

const REQUIRED_SEMANTIC_TOKENS = [
    "--color-bg",
    "--color-surface",
    "--color-surface-subtle",
    "--color-surface-raised",
    "--color-backdrop",
    "--color-border",
    "--color-border-strong",
    "--color-text",
    "--color-text-secondary",
    "--color-muted",
    "--color-link",
    "--color-primary",
    "--color-on-primary",
    "--color-primary-soft",
    "--color-on-primary-soft",
    "--color-success",
    "--color-on-success",
    "--color-warning",
    "--color-on-warning",
    "--color-danger",
    "--color-on-danger",
    "--code-bg",
    "--code-text",
    "--code-gutter",
    "--table-head-bg",
    "--table-head-text",
    "--cal-heat-1",
    "--cal-heat-4",
];

function readNormalized(relPath) {
    return fs.readFileSync(path.join(PROJECT_ROOT, relPath), "utf8").replace(/\r\n/g, "\n");
}

function stripComments(cssText) {
    return cssText.replace(/\/\*[\s\S]*?\*\//g, "");
}

function walkCssFiles(dir, out) {
    if (!fs.existsSync(dir)) return;
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        if (entry.isDirectory()) {
            if (SKIP_DIRS.has(entry.name)) continue;
            walkCssFiles(path.join(dir, entry.name), out);
        } else if (entry.isFile() && entry.name.endsWith(".css")) {
            const rel = path.relative(PROJECT_ROOT, path.join(dir, entry.name)).replace(/\\/g, "/");
            out.push(rel);
        }
    }
}

function discoverProjectCssFiles() {
    const files = [];
    walkCssFiles(path.join(PROJECT_ROOT, "myblog", "static"), files);
    const appsDir = path.join(PROJECT_ROOT, "myblog", "apps");
    if (fs.existsSync(appsDir)) {
        for (const entry of fs.readdirSync(appsDir, { withFileTypes: true })) {
            if (entry.isDirectory() && !SKIP_DIRS.has(entry.name)) {
                walkCssFiles(path.join(appsDir, entry.name, "static"), files);
            }
        }
    }
    return files.sort();
}

function walkHtmlFiles(dir, out) {
    if (!fs.existsSync(dir)) return;
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        if (entry.isDirectory()) {
            if (SKIP_DIRS.has(entry.name)) continue;
            walkHtmlFiles(path.join(dir, entry.name), out);
        } else if (entry.isFile() && entry.name.endsWith(".html")) {
            const rel = path.relative(PROJECT_ROOT, path.join(dir, entry.name)).replace(/\\/g, "/");
            out.push(rel);
        }
    }
}

function discoverProjectHtmlFiles() {
    const files = [];
    walkHtmlFiles(path.join(PROJECT_ROOT, "myblog", "templates"), files);
    const appsDir = path.join(PROJECT_ROOT, "myblog", "apps");
    if (fs.existsSync(appsDir)) {
        for (const entry of fs.readdirSync(appsDir, { withFileTypes: true })) {
            if (entry.isDirectory() && !SKIP_DIRS.has(entry.name)) {
                walkHtmlFiles(path.join(appsDir, entry.name, "templates"), files);
            }
        }
    }
    return files.sort();
}

function splitSelectorList(prelude) {
    const selectors = [];
    let current = "";
    let parenDepth = 0;
    let bracketDepth = 0;
    let quote = null;

    for (let i = 0; i < prelude.length; i += 1) {
        const ch = prelude[i];
        if (quote) {
            current += ch;
            if (ch === "\\" && i + 1 < prelude.length) {
                i += 1;
                current += prelude[i];
                continue;
            }
            if (ch === quote) quote = null;
            continue;
        }
        if (ch === "\"" || ch === "'") {
            quote = ch;
            current += ch;
        } else if (ch === "(") {
            parenDepth += 1;
            current += ch;
        } else if (ch === ")") {
            parenDepth = Math.max(0, parenDepth - 1);
            current += ch;
        } else if (ch === "[") {
            bracketDepth += 1;
            current += ch;
        } else if (ch === "]") {
            bracketDepth = Math.max(0, bracketDepth - 1);
            current += ch;
        } else if (ch === "," && parenDepth === 0 && bracketDepth === 0) {
            const normalized = current.replace(/\s+/g, " ").trim();
            if (normalized) selectors.push(normalized);
            current = "";
        } else {
            current += ch;
        }
    }

    const trailing = current.replace(/\s+/g, " ").trim();
    if (trailing) selectors.push(trailing);
    return selectors;
}

function parseTopLevelRules(cssText) {
    const cleaned = stripComments(cssText);
    const rules = [];
    const n = cleaned.length;
    let i = 0;

    while (i < n) {
        while (i < n && /\s/.test(cleaned[i])) i += 1;
        if (i >= n) break;

        if (cleaned[i] === "@") {
            let quote = null;
            while (i < n) {
                const ch = cleaned[i];
                if (quote) {
                    if (ch === "\\" && i + 1 < n) {
                        i += 2;
                        continue;
                    }
                    if (ch === quote) quote = null;
                } else if (ch === "\"" || ch === "'") {
                    quote = ch;
                } else if (ch === ";") {
                    i += 1;
                    break;
                } else if (ch === "{") {
                    let depth = 1;
                    i += 1;
                    while (i < n && depth > 0) {
                        const c2 = cleaned[i];
                        if (quote) {
                            if (c2 === "\\" && i + 1 < n) {
                                i += 2;
                                continue;
                            }
                            if (c2 === quote) quote = null;
                        } else if (c2 === "\"" || c2 === "'") {
                            quote = c2;
                        } else if (c2 === "{") {
                            depth += 1;
                        } else if (c2 === "}") {
                            depth -= 1;
                        }
                        i += 1;
                    }
                    break;
                }
                i += 1;
            }
            continue;
        }

        const selectorStart = i;
        let quote = null;
        while (i < n) {
            const ch = cleaned[i];
            if (quote) {
                if (ch === "\\" && i + 1 < n) {
                    i += 2;
                    continue;
                }
                if (ch === quote) quote = null;
            } else if (ch === "\"" || ch === "'") {
                quote = ch;
            } else if (ch === "{") {
                break;
            }
            i += 1;
        }
        if (i >= n) break;

        const prelude = cleaned.slice(selectorStart, i);
        const bodyStart = i + 1;
        let depth = 1;
        i += 1;
        quote = null;
        while (i < n && depth > 0) {
            const ch = cleaned[i];
            if (quote) {
                if (ch === "\\" && i + 1 < n) {
                    i += 2;
                    continue;
                }
                if (ch === quote) quote = null;
            } else if (ch === "\"" || ch === "'") {
                quote = ch;
            } else if (ch === "{") {
                depth += 1;
            } else if (ch === "}") {
                depth -= 1;
            }
            i += 1;
        }
        const body = cleaned.slice(bodyStart, i - 1);
        rules.push({
            selectors: splitSelectorList(prelude),
            body,
        });
    }

    return rules;
}

function parseTokensDeclarations(cssText) {
    return parseTopLevelRules(cssText).map(({ selectors, body }) => {
        const vars = {};
        for (const match of body.matchAll(/(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+);/g)) {
            vars[match[1]] = match[2].trim();
        }
        const schemeMatch = body.match(/\bcolor-scheme\s*:\s*([^;]+);/i);
        return {
            selectors,
            vars,
            colorScheme: schemeMatch ? schemeMatch[1].trim().toLowerCase() : null,
        };
    });
}

function resolveVariant(blocks, activeSelectors) {
    const env = {};
    let colorScheme = null;
    for (const block of blocks) {
        if (block.selectors.some((sel) => activeSelectors.has(sel))) {
            Object.assign(env, block.vars);
            if (block.colorScheme) {
                colorScheme = block.colorScheme;
            }
        }
    }
    const resolved = {};
    for (const [key, rawVal] of Object.entries(env)) {
        let cur = rawVal;
        for (let step = 0; step < 6; step += 1) {
            const ref = cur.match(/^var\((--[a-zA-Z0-9_-]+)\)$/);
            if (!ref || !(ref[1] in env)) break;
            cur = env[ref[1]];
        }
        resolved[key] = cur;
    }
    return { tokens: resolved, colorScheme };
}

function countMatches(text, regex) {
    const matches = text.match(regex);
    return matches ? matches.length : 0;
}

const ALL_CSS_FILES = discoverProjectCssFiles();
const FRONTEND_CSS_FILES = ALL_CSS_FILES.filter(
    (rel) => rel !== TOKENS_CSS_REL && !ADMIN_CSS_SET.has(rel),
);

test("a. 级联层序契约冻结在 tokens.css 首语句，且全站非 vendor CSS 禁止 @import 与冲突 @layer", () => {
    assert.ok(ALL_CSS_FILES.includes(TOKENS_CSS_REL), `未发现令牌文件: ${TOKENS_CSS_REL}`);

    const tokensStripped = stripComments(readNormalized(TOKENS_CSS_REL)).trimStart();
    const firstSemi = tokensStripped.indexOf(";");
    const firstBrace = tokensStripped.indexOf("{");
    assert.ok(
        firstSemi !== -1 && (firstBrace === -1 || firstSemi < firstBrace),
        `${TOKENS_CSS_REL} 剥离注释后的首个 CSS 语句必须出现在首个 '{' 之前`,
    );
    const firstStatement = tokensStripped.slice(0, firstSemi + 1).replace(/\s+/g, " ").trim();
    assert.equal(
        firstStatement,
        FROZEN_LAYER_STATEMENT,
        `${TOKENS_CSS_REL} 首语句必须严格等于冻结级联层序 "${FROZEN_LAYER_STATEMENT}"，实际为 "${firstStatement}"`,
    );

    const violations = [];
    for (const rel of ALL_CSS_FILES) {
        const stripped = stripComments(readNormalized(rel));
        if (/@import\b/i.test(stripped)) {
            violations.push(`${rel}: 禁止使用 @import`);
        }

        let statementCount = 0;
        for (const match of stripped.matchAll(/@layer\b([^;{]*)([;{])/gi)) {
            const rawNames = match[1].trim();
            const delimiter = match[2];
            if (delimiter === ";") {
                statementCount += 1;
                if (rel !== TOKENS_CSS_REL) {
                    violations.push(`${rel}: 禁止在 tokens.css 之外声明语句级 @layer 顺序 ("@layer ${rawNames};")`);
                } else if (statementCount > 1) {
                    violations.push(`${rel}: 禁止重复声明语句级 @layer 顺序 ("@layer ${rawNames};")`);
                }
            } else {
                if (!rawNames || !FROZEN_LAYER_SET.has(rawNames)) {
                    violations.push(
                        `${rel}: 块级 @layer 仅允许使用冻结的 8 个层名之一 (${FROZEN_LAYERS.join(", ")})，实际为 "@layer ${rawNames || "<anonymous>"} {"`,
                    );
                }
            }
        }
    }

    assert.deepEqual(
        violations,
        [],
        `级联层序或 @import 契约检查失败：\n${violations.join("\n")}`,
    );
});

test("b. tokens.css 6 套色板x昼夜语义令牌完整，且 7 个历史别名保持隔离不扩散", () => {
    const tokensRaw = readNormalized(TOKENS_CSS_REL);
    const tokensStripped = stripComments(tokensRaw);
    const blocks = parseTokensDeclarations(tokensRaw);

    const variants = [
        {
            name: "botanical-editorial/light",
            expectedScheme: "light",
            selectors: new Set([
                ":root",
                ':root[data-palette="mist-blue"]',
                ':root[data-palette="botanical-editorial"]',
                ':root[data-palette="botanical-editorial"][data-theme="light"]',
            ]),
        },
        {
            name: "botanical-editorial/dark",
            expectedScheme: "dark",
            selectors: new Set([
                ":root",
                ':root[data-palette="mist-blue"]',
                ':root[data-theme="dark"]',
                ':root[data-palette="botanical-editorial"][data-theme="dark"]',
            ]),
        },
        {
            name: "mist-blue/light",
            expectedScheme: "light",
            selectors: new Set([
                ":root",
                ':root[data-palette="mist-blue"]',
                ':root[data-palette="mist-blue"][data-theme="light"]',
            ]),
        },
        {
            name: "mist-blue/dark",
            expectedScheme: "dark",
            selectors: new Set([
                ":root",
                ':root[data-palette="mist-blue"]',
                ':root[data-theme="dark"]',
                ':root[data-palette="mist-blue"][data-theme="dark"]',
            ]),
        },
        {
            name: "moss-lab/light",
            expectedScheme: "light",
            selectors: new Set([
                ":root",
                ':root[data-palette="mist-blue"]',
                ':root[data-palette="moss-lab"]',
                ':root[data-palette="moss-lab"][data-theme="light"]',
            ]),
        },
        {
            name: "moss-lab/dark",
            expectedScheme: "dark",
            selectors: new Set([
                ":root",
                ':root[data-palette="mist-blue"]',
                ':root[data-theme="dark"]',
                ':root[data-palette="moss-lab"][data-theme="dark"]',
            ]),
        },
    ];

    for (const variant of variants) {
        const { tokens, colorScheme } = resolveVariant(blocks, variant.selectors);
        assert.equal(
            colorScheme,
            variant.expectedScheme,
            `${TOKENS_CSS_REL} 中 ${variant.name} 缺少或错配 color-scheme（期望 ${variant.expectedScheme}，实际 ${colorScheme}）`,
        );
        for (const tokenName of REQUIRED_SEMANTIC_TOKENS) {
            assert.ok(
                typeof tokens[tokenName] === "string" && tokens[tokenName].length > 0,
                `${TOKENS_CSS_REL} 中 ${variant.name} 缺少核心语义令牌 ${tokenName}`,
            );
        }
    }

    for (const requiredMedia of [
        "@media (prefers-color-scheme: dark)",
        "@media print",
        "@media (forced-colors: active)",
    ]) {
        assert.ok(
            tokensStripped.includes(requiredMedia),
            `${TOKENS_CSS_REL} 必须保留兜底媒体查询 ${requiredMedia}`,
        );
    }

    const rootEnv = resolveVariant(blocks, new Set([":root"])).tokens;
    for (const alias of LEGACY_ALIASES) {
        assert.ok(
            alias in rootEnv,
            `${TOKENS_CSS_REL} 必须暂保留历史兼容别名 ${alias}（待 F3/F4 迁出）`,
        );
    }

    const aliasViolations = [];
    for (const rel of ALL_CSS_FILES) {
        if (LEGACY_ALIAS_ALLOWED_FILES.has(rel)) continue;
        const stripped = stripComments(readNormalized(rel));
        for (const alias of LEGACY_ALIASES) {
            const pattern = new RegExp(`(?<![a-zA-Z0-9_-])${alias}(?![a-zA-Z0-9_-])`, "g");
            const hits = countMatches(stripped, pattern);
            if (hits > 0) {
                aliasViolations.push(`${rel}: 禁止新增引用历史兼容别名 ${alias}（命中 ${hits} 处）`);
            }
        }
    }
    assert.deepEqual(
        aliasViolations,
        [],
        `历史兼容别名越界引用检查失败：\n${aliasViolations.join("\n")}`,
    );
});

test("c. 前台业务 CSS 卫生门禁（零裸 hex、零 transition all，--palette/data-palette/!important 严格棘轮）", () => {
    assert.ok(FRONTEND_CSS_FILES.length > 0, "未发现前台业务 CSS 文件");
    const violations = [];

    for (const rel of FRONTEND_CSS_FILES) {
        const stripped = stripComments(readNormalized(rel));

        const hexCount = countMatches(stripped, /#[0-9a-fA-F]{3,8}\b/g);
        if (hexCount > 0) {
            violations.push(`${rel}: 前台业务 CSS 禁止裸 #hex 色值（发现 ${hexCount} 处）`);
        }

        const transitionAllCount = countMatches(stripped, /transition(?:-property)?\s*:[^;{}]*\ball\b/gi);
        if (transitionAllCount > 0) {
            violations.push(`${rel}: 前台业务 CSS 禁止 transition: all（发现 ${transitionAllCount} 处）`);
        }

        const paletteVarLimit = FRONTEND_PALETTE_VAR_RATCHET[rel] || 0;
        const paletteVarCount = countMatches(stripped, /--palette-[a-zA-Z0-9_-]+/g);
        if (paletteVarCount > paletteVarLimit) {
            violations.push(
                `${rel}: --palette-* 引用超上限（当前 ${paletteVarCount} > 上限 ${paletteVarLimit}）`,
            );
        }

        const dataPaletteLimit = FRONTEND_DATA_PALETTE_RATCHET[rel] || 0;
        const dataPaletteCount = countMatches(stripped, /data-palette/g);
        if (dataPaletteCount > dataPaletteLimit) {
            violations.push(
                `${rel}: data-palette 选择器耦合超上限（当前 ${dataPaletteCount} > 上限 ${dataPaletteLimit}）`,
            );
        }

        const importantLimit = FRONTEND_IMPORTANT_RATCHET[rel] || 0;
        const importantCount = countMatches(stripped, /!important\b/gi);
        if (importantCount > importantLimit) {
            violations.push(
                `${rel}: !important 数量超上限（当前 ${importantCount} > 上限 ${importantLimit}）`,
            );
        }
    }

    assert.deepEqual(
        violations,
        [],
        `前台业务 CSS 卫生门禁检查失败：\n${violations.join("\n")}`,
    );
});

test("d. 跨文件顶层重复选择器棘轮（myblog.css ∩ detail-layout.css 仅限 7 个冻结白名单）", () => {
    const myblogSelectors = new Set();
    for (const rule of parseTopLevelRules(readNormalized(MYBLOG_CSS_REL))) {
        for (const sel of rule.selectors) myblogSelectors.add(sel);
    }

    const detailSelectors = new Set();
    for (const rule of parseTopLevelRules(readNormalized(DETAIL_LAYOUT_CSS_REL))) {
        for (const sel of rule.selectors) detailSelectors.add(sel);
    }

    const intersection = [...myblogSelectors].filter((sel) => detailSelectors.has(sel)).sort();
    const unexpected = intersection.filter((sel) => !DUPLICATE_SELECTOR_WHITELIST.has(sel));
    assert.deepEqual(
        unexpected,
        [],
        `myblog.css 与 detail-layout.css 新增了白名单之外的顶层重复选择器：${unexpected.join(", ")}`,
    );
});

test("e. 大单体 CSS 体积棘轮（LF 归一化 UTF-8 字节不得继续膨胀）", () => {
    const violations = [];
    for (const [rel, maxBytes] of Object.entries(MONOLITH_BYTE_RATCHET)) {
        const normalized = readNormalized(rel);
        const actualBytes = Buffer.byteLength(normalized, "utf8");
        if (actualBytes > maxBytes) {
            violations.push(`${rel}: LF 归一化体积超上限（当前 ${actualBytes} B > 上限 ${maxBytes} B）`);
        }
    }
    assert.deepEqual(
        violations,
        [],
        `大单体 CSS 体积棘轮检查失败：\n${violations.join("\n")}`,
    );
});

test("f. 后台 CSS 只读棘轮（仅防恶化，不触碰后台视觉）", () => {
    const violations = [];
    for (const [rel, limits] of Object.entries(ADMIN_CSS_RATCHET)) {
        assert.ok(ALL_CSS_FILES.includes(rel), `缺少后台 CSS 白名单文件: ${rel}`);
        const stripped = stripComments(readNormalized(rel));

        const hexCount = countMatches(stripped, /#[0-9a-fA-F]{3,8}\b/g);
        if (hexCount > limits.hex) {
            violations.push(`${rel}: 裸 #hex 数量超上限（当前 ${hexCount} > 上限 ${limits.hex}）`);
        }

        const importantCount = countMatches(stripped, /!important\b/gi);
        if (importantCount > limits.important) {
            violations.push(`${rel}: !important 数量超上限（当前 ${importantCount} > 上限 ${limits.important}）`);
        }

        const transitionAllCount = countMatches(stripped, /transition(?:-property)?\s*:[^;{}]*\ball\b/gi);
        if (transitionAllCount > limits.transitionAll) {
            violations.push(
                `${rel}: transition: all 数量超上限（当前 ${transitionAllCount} > 上限 ${limits.transitionAll}）`,
            );
        }
    }
    assert.deepEqual(
        violations,
        [],
        `后台 CSS 只读棘轮检查失败：\n${violations.join("\n")}`,
    );
});

test("g. 复用公共列表/筛选/分页模式的前台顶层模板必须加载 css/patterns/listing.css", () => {
    const LISTING_CSS_REF = "css/patterns/listing.css";
    const LISTING_PATTERN_RE = /\blisting-search-group\b|\blisting-date-range\b|_listing_pagination\.html|_listing_filters\.html/;
    const REQUIRED_SEARCH_PROTECTED = [
        "myblog/apps/search/templates/search/search.html",
        "myblog/apps/people/templates/people/author_detail.html",
    ];

    const htmlFiles = discoverProjectHtmlFiles();
    const topLevelFrontendTemplates = htmlFiles.filter((rel) => {
        const base = path.basename(rel);
        if (base.startsWith("_")) return false;
        if (rel.includes("/admin/") || rel.includes("/wagtailadmin/")) return false;
        return true;
    });

    const matchedConsumers = [];
    const violations = [];
    for (const rel of topLevelFrontendTemplates) {
        const content = readNormalized(rel);
        if (!LISTING_PATTERN_RE.test(content)) continue;
        matchedConsumers.push(rel);
        if (!content.includes(LISTING_CSS_REF)) {
            violations.push(`${rel}: 使用了公共列表筛选/分页模式，但未加载 ${LISTING_CSS_REF}`);
        }
    }

    for (const protectedRel of REQUIRED_SEARCH_PROTECTED) {
        assert.ok(
            matchedConsumers.includes(protectedRel),
            `受保护模板未被回归用例覆盖: ${protectedRel}`,
        );
        const content = readNormalized(protectedRel);
        const listingIdx = content.indexOf(LISTING_CSS_REF);
        const searchIdx = content.indexOf("css/pages/search.css");
        assert.ok(
            listingIdx !== -1 && (searchIdx === -1 || listingIdx < searchIdx),
            `${protectedRel}: ${LISTING_CSS_REF} 必须在 css/pages/search.css 之前加载`,
        );
    }

    assert.deepEqual(
        violations,
        [],
        `公共列表模式 CSS 加载契约检查失败：\n${violations.join("\n")}`,
    );
});
