# 05 · AI 创作助手与 Markdown 导入实现

> **适用范围**：`content_ai`（第 1–3 期全量已落地）与 `markdown_import` 共用底座。
> **架构定位**：借鉴 WordPress 7.0 三层解耦思路（统一连接器 + 能力注册表 + 人工把关编辑器），不引入 `wagtail-ai` 等重型插件，全站零页面硬编码。

---

## 一、 三层解耦架构与共享底座

编辑页的 AI 创作助手在「工作台 / 快捷入口」中提供运营总览。`editor_bootstrap_view` 先校验页面编辑权限，再复用 `can_view_analytics_menu` 判断是否返回 `analytics_operations_url`。没有权限时不显示链接。链接在新标签页打开已有的运营与审核看板，不保存或发布当前文章；看板仍自行校验权限。

```text
第 3 层：交互入口层
  ├─ 页面新建/编辑页右侧「AI 创作助手」5 Tab 抽屉（元数据 / 生成大纲 / 段落改写 / 发布体检 / 插图注释）
  ├─ 媒体库独立编辑/上传页 & 全站「选择一个图片 → 上传」弹窗「AI 图片注释助手」卡片
  ├─ 超管工作台：/admin/content-ai/channels/（渠道池）与 /admin/content-ai/settings/（站点路由）
  └─ 桌面端/CLI Markdown 批量导入工具（/api/markdown-import/*，共用同一渠道与引擎）
             │
第 2 层：能力注册表与编排层（content_ai，零硬编码具体 Page 类）
  ├─ AIAuthoringRegistry：BlogPage / GuidePage / ProjectPage 在各自 apps.py 自注册适配器
  ├─ AIPromptTemplate（10 套预置模板，修改内容事务内原子自增 version）+ AIPromptBinding（三层自动继承）
  ├─ services.py（元数据）/ writing.py（大纲/改写/体检）/ vision.py（双场景视觉注释）
  └─ text_extractor.py（多积木纯文本提取）+ ratelimit.py（Redis 限流与 Lua 原子 CAS 释锁）
             │
第 1 层：安全连接器与渠道路由层（content_ai/engine/）
  ├─ AIChannel（MultiFernet 加密存密钥，禁 RevisionMixin）+ AIServiceSettings（文本/视觉路由解耦）
  ├─ network_guard.py（URL 标准化 + PinnedSSRFNetworkBackend 建连钉死 IP + 禁 3xx 重定向 + 有界流式读取）
  └─ OpenAISDKProvider / HttpxProvider（纯文本 + 多模态 JPEG Data URL，强制 store=False，max_retries=0）
```

---

## 二、 后台 AI 渠道管理与密钥/SSRF 安全设计

1. **数据库加密渠道池（`/admin/content-ai/channels/`，仅 `is_superuser` 可访问）**：
   - 支持自定义 API 域名（自动剥离多余 `/` 或重复 `/v1`，支持自定义 `api_path_prefix` 如 `/coding/v1`）、驱动（`openai_sdk`/`httpx`）、协议模式（`chat_completions` / `chat_json_object` / `responses`）、单次超时（3–60 秒）与摘要预算；
   - **零明文落库与零回显**：密钥通过 `cryptography.fernet.MultiFernet` 加密存库（主密钥由服务端 `CONTENT_AI_ENCRYPTION_KEYS` 注入，`DEBUG=False` 未配置时 Fail-Closed 拒绝操作，**绝不退回 Django `SECRET_KEY`**）；编辑页留空保留原密钥（使用 `update_fields` 防并发覆盖），仅只读展示脱敏尾号，无明文显示按钮，且全链路标注 `@sensitive_post_parameters` / `@sensitive_variables`；
   - **一键拉取上游模型与单模型探针**：`POST /admin/content-ai/channels/<id>/fetch-models/` 仅认已落库渠道 ID，2 MiB 流式上限拉取 `/models` 并支持关键词搜索多选或手填模型名；`POST .../test/` 发送 `max_output_tokens=16`、`store=False` 真实探针返回耗时与诊断；
   - 提供密钥管理命令：`python manage.py generate_ai_encryption_key` 与 `python manage.py rotate_ai_channel_keys`（行级锁零停机轮换）。
2. **站点 AI 总开关与路由（`/admin/content-ai/settings/`，仅 `is_superuser` 可访问，已移除 Wagtail 原生 `@register_setting` 防绕过）**：
   - `ai_enabled` 总开关一票否决（关闭或数据库查询异常时一律 Fail-Closed 禁外发，绝不偷调旧环境变量）；
   - 纯文本与视觉识图渠道/模型彻底解耦，级联下拉选择（如选定文本渠道 → `gemini-3.5-flash-lite`）；
   - **SSRF 全链路硬防线**：`PinnedSSRFNetworkBackend` 每次 TCP 建连前校验 DNS 全部 IP 并直接钉死合法 IP（保留原始 `Host` 与 TLS SNI），永久封禁 `169.254.0.0/16`、`fe80::/10`、`0.0.0.0/8` 与 3xx 重定向；仅当服务端显式开启 `CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS=1` 且命中白名单 CIDR 时允许内网自建端点。

---

## 三、 五大创作能力与三期完整功能清单

| Tab / 入口 | 接口端点 | 核心能力与安全保护 |
| --- | --- | --- |
| **1. 元数据（第 1 期）** | `POST /admin/content-ai/editor/generate/` | 只读当前编辑器 `body`，不读取旧简介或数据库里的正式稿。按栏目祖先链 → 页面类型 → 站点默认匹配提示词模板；博客使用下方专用规则，其他类型保留原四区采样与本地兜底。博客简介为空时可采纳为单个 Markdown 块，已有内容时只提供对比、复制；新建页标题回填仍联动 `slug`，采纳可撤销。 |
| **2. 生成大纲（第 2 期）** | `POST /admin/content-ai/editor/outline/` | 5 套结构风格（通用长文 / 技术复盘 / 公文行测 / 实操指南 / 项目介绍）；安全追加到 `body` 末尾绝不覆盖已有积木；`GuidePage` 支持输出「导读 `lead` + 步骤 `step`」卡片并自动转为合法 Draftail `ContentState` JSON；支持撤销插入 |
| **3. 段落改写（第 2 期）** | `POST /admin/content-ai/editor/rewrite/` | 一键读取当前 Vditor 选区或下拉载入单个 Markdown 块；6 种动作（润色 / 精简 / 扩写 / 严谨公文或技术风 / 纠错 / 转表格或列表）；发前将 `asset://` 等媒体引用替换为安全占位符、回传无损还原并检测丢图告警；服务端计算行级 Diff，前端提供「行级 Diff / 双栏对比」与冲突感知替换/撤销 |
| **4. 发布体检（第 2 期 + UX-04 + UX-08 + UX-21）** | `POST /admin/content-ai/editor/structure-check/` | 毫秒级本地规则体检（标题/摘要/标签/封面/字数/标题跳级含代码块防误报/空章节/超长段/`TODO` 占位词，以及扫描原始积木识别空 `alt` 与文件名式图片描述并提示行测配图不泄题，汇总为单条 `suggestion`）+ **UX-21 学习材料发布前专项体检**（由 `AIPageAdapter.study_check_fields` 声明启用、仅博客 `body` 开启，复用 `markdown-it-py` 逐块解析并跳过代码围栏，本地确定性检查 `study_missing_answer` / `study_answer_first_line` / `study_question_heading` / `study_material_pairing` 四类问题，答案首行告警绝不回显真实答案，独立 50 条上限与异常隔离，前台抽屉在有学习问题时提供「全部问题 / 学习材料」筛选与可折叠学习分组，无问题时隐藏）+ 页面适配器专属门禁预检（如指南缺 `step`/`topic`）+ 可选 AI 深度可读性审读；**UX-08 结构化 `target`（`field` / `block` / `snippet` / `null`）**支持一键关闭抽屉、切原生 Tab、展开折叠积木并在长 Markdown 块内滚动 Vditor 高亮选区，正文或元数据变更后禁用旧定位并提示重检；纯只读定位，不修改正文、不替代系统发布校验 |
| **5. 图片注释（第 3 期）** | `POST /admin/content-ai/images/annotate/`<br>`POST /admin/content-ai/editor/image-annotate/` | 覆盖媒体库编辑/上传页、**全站「选择一个图片 → 上传」弹窗**（一键填标题/描述 Alt/词库对齐标签/图注）及文章正文 `image`/`media_text`/`step` 插图块上下文注释（结合前后 ~300 字脱敏上下文，**绝不修改全站共享媒体库**）；Pillow 纯内存先限流再解码、先缩放 ≤1024px 再重建像素彻底剥离 EXIF/GPS；受限图与未保存上传强制 HTTP `409` 二次确认；跨作者实例权限严格隔离；前端插图块绑定 `blockId + imageId` 防排序删块错位 |

### 博客元数据：正文选材、完整简介与重点标签

- 适配器按目标页面类型启用策略；博客编辑器提交实时积木，Markdown 导入只清洗给模型的 AI 副本，不改变待导入正文。富文本和 Markdown 是主输入，图文混排只取 `body`，代码有独立预算；图片、音视频、附件、交互 HTML 和未声明积木均不参与，且不将媒体 Alt、图注或地址当正文。跳过的媒体不占 300 个有效块配额，原始块最多扫描 2,000 个。
- 富文本和图文混排正文超过单块原始上限时，保留到最后一个可安全切分的完整块；没有换行也不会把已完整读到的段落清空。不从未闭合的表格、答案引用或媒体内部切分，仍明确提示有正文未读取。Markdown 和代码继续只保留完整行。
- 表格有明确结构且不超过 10 个数据行、1,200 字符时才取完整文字；超限留表题、明确表头、明确行标题及省略提示。管道表不将表头和分隔线算作数据行，也不推断首列是行标题。长文超过渠道输入预算时先给各节保留实质正文，再补细节；`digest_stats` 和警告区分章节未纳入与提取硬上限。
- 简介普通文章最多 300 字、复杂文章最多 500 字，按清洗后的正文规模定档，不随渠道输入预算改变。合法结构化响应里的简介超限或不完整时，剩余至少 5 秒且有尝试配额才单独重写一次；失败不给可采纳简介，不硬截，不拿正文开头冒充。后台建议里的 `intro` 为 `null`，导入响应的 `summary` 为空字符串，已有简介不因此被覆盖。
- 标签以正文重点排序，目标 3–10 个，不足不凑。站内词库只提供在本次发送正文里实际命中的候选，不补无关词。模型在同一次请求中给出标签和原文短引；后端核对短引连续出现在实际发送的正文段落，并含完整标签词。有效标签少于 3 个时，只有同时匹配已发送的小节名、还能独立找到正文原句的候选才可补足；不能用模型的改写冒充原文，也不能只凭标题。对外接口仍返回标签字符串数组，不添加同义词表。
- 新词关闭时只供参考；开启后也默认不勾选，编辑器按建议顺序回填已选项，无选中项不清除原标签。未调用外部模型时仍可从清洗后正文推荐实际命中的站内标签，但不给截断的简介。共享层仍保留随机编号等词库噪声过滤。
- 对模型已提出、但引句未通过核验的考点，`3. 最短路径` 等明确编号小节可辅助复核，仍须在实际发送的普通正文里独立找到同句依据。标题、表格与答案不作标签证据，本次不改站内词库的候选规则。
- 当博客已有标题明确是讲话时，标题提示明确要求保留讲话体裁，不改写为会议报道；新闻稿不加这条提示。导读若误写成介绍会议盛况或召开情况，走原有的一次重写规则；正常叙述发表讲话或召开会议的目的不在此限。这些规则不等同于对所有生成事实做通用核验。
- 生产库的「理论学习文库」模板（`theory_study` v5）要求简介保留原文的主体、范围与语气，不把相邻论述合并成更强的主张；标签把正文中心术语排在首位，优先选有正文解释的具体机制，并从同一段原文短引中直接提取。此轮只修改 `summary`、`tags` 提示词，未修改模型路由或栏目绑定。模板仍需手选；简介和标题生成后仍需与原文对照。

### 3.1 只读标签建议与相关文章候选后台面板（`CONTENT-01` / `CONTENT-02`，Stage B 已实现）

- **后端接口（`content_ai/suggestion_views.py`）**：注册 `POST /admin/content-suggestions/editor/preview/`（`@require_admin_access`、`@require_POST`、`@csrf_protect`），前置检查 ASCII `Content-Length` 并强制 `512 KiB` 请求体硬上限，严格交叉核验 Host、`Site` 与可选 `site_id` 及嵌套子站 `403` 守卫，复用 `authorize_page_ai_action()` 完成编辑/新建对象级权限校验，服务端派生 `parent_path`；优先读取顶层 `session_nonce`（兼容回退 `snapshot.session_nonce`），调用 `discovery.tag_suggestions` 与 `discovery.related_candidates` 返回只读结果（`related` 不透传原始 `score`，零写库、零 Mongo 读取）。
- **前端面板（`admin-content-suggestions.js` / `admin-content-suggestions.css`）**：通过 `wagtail_hooks.py` 注入独立配置 `window.CONTENT_SUGGESTIONS_CONFIG` 与静态资源（当前 `CONTENT_AI_ASSET_VERSION = "20261228b"`），不改变既有 `CONTENT_AI_EDITOR_CONFIG` 与 `admin-ai-assistant.js`；纯 DOM `textContent` 安全渲染（零 `innerHTML`、零内联样式、严格相对路径校验）、白名单提取语义块（排除 `interactive_html`/`code`/`table`/`image`/`embed`/`answer`/凭据）、不截断 ≥6 个正式标签、追加式单条/全部采纳、纯内存忽略/撤销（零浏览器持久化），并用 `requestSeq` + `session_nonce` + 采纳前实时签名复核拦截陈旧响应；`ebd3907` 补充桌面端 `@media screen and (min-width: 50em)` 下 `body:has(.w-minimap__collapse-all--floating) .cs-panel { margin-block-start: 3.5rem; }` 避让 Wagtail 8.1.1 浮动「全部收起」按钮（顶部 `gap=20px`），并对 `#id_tags` 绑定 jQuery 命名空间事件 `change.contentSuggestions`（`destroy()` 对称 `.off()` 解绑），修复 `tag-it.js` 删除芯片时不派发原生 `change` 导致未提示过期的问题；`GuidePage` 显示 `GuideRelatedPage` 人工关联说明。

---

## 四、 多页面 Markdown 批量导入（`markdown_import`）

- 路由前缀 `/api/markdown-import/`，支持一次性短期配对码兑换 Bearer Token（与 `MemberProfile.session_epoch` 联动吊销）、三步幂等流程（`preflight` → `jobs` + SHA-256 附件校验上传 → `commit` 建脱水草稿）；
- **可选显式作者绑定（`edits["author_ids"]` / CLI `--author-id`）**：非受限角色（超管/编辑等）可通过 `edits["author_ids"]`（最多 20 个正整数 `Person` ID，自动去重保序）在 `preflight` / `jobs` / `commit` 三阶段校验并绑定任意带 `authors -> people.Person` 关系的页面署名；拒绝系统内置「佚名」与不存在 ID，受限作者返回 `403 author_binding_forbidden` 并继续沿用本人名片自动预填；
- `markdown_import/ai/*` 已收敛为指向 `content_ai/engine/*` 的薄兼容转发层，`/api/markdown-import/ai/suggest/` 统一复用 `content_ai` 后台加密渠道配置、站点总开关、限流与 `content_ai.use_ai_assistant` + 目标 `parent_id` 双重权限校验；
- 导入目标为博客时，AI 建议共用上节的选材与 300/500 字、最多 10 标签约定；目标为指南、项目等时保持原契约。预置模板初始化只补缺失记录，不自动覆盖后台已有模板。
- **解析器与排版对齐**：`parser.py` 在非代码区支持提取并重写 Typora 常见的本地 HTML `<img src="...">`（自动将 `style="zoom:50%"` / `width="320"` 转为 `|50%` / `|320` 修饰符），重写 Markdown 链接时保留可选 `"图注"` 与管道排版修饰；支持界面/命令行 `edits["cover"]` 封面覆盖；遇到本地音视频/字幕后缀（`.mp4/.mp3/.srt/.vtt/.lrc` 等）不误当普通文档上传，而是输出 `local_av_media_not_imported` 友好提醒引导前往后台「音视频中心」分片断点续传；
- **桌面 GUI 与 CLI 客户端（`tools/markdown_import/`）**：
  - 根据服务端 `/api/markdown-import/catalog/` 动态下发的 `fields` 自动渲染各详情页专属表单（日期、跨目录本地封面选图、指南主题下拉、项目仓库等，新增页面类型客户端零改动）；
  - **父栏目查询性能与客户端防竞态**：后端 `permissions.py:list_allowed_parents()` 将站点、页面类型、别名、回收站路径前缀、`OwnershipPagePermissionPolicy` 权限范围与关键词 `q`（支持 ID/标题/路径/非叶子祖先标题）统一下推至 SQL，并用 treebeard `path` 切分一次性批量查询祖先标题完成 O(N) 内存面包屑组装（消除循环 `.specific()` 与 `get_ancestors()` N+1，查询数收敛为 O(1)）；`catalog_view` 新增向后兼容的 `mode=parents` 与 `include_child_types=0|1` 轻量模式；桌面端 `gui.py` 连接时并行拉取目录与 AI 模板，后续切换/搜索改走 `mode=parents&include_child_types=0`，配合 `parent_request_seq` 防乱序与全量容器本地 0ms 过滤，不覆盖用户输入搜索词；
  - 接入 `/api/markdown-import/ai/templates/` 拉取后台 10 套提示词模板（默认随栏目/页面类型自动继承），支持补充指令与后端告警/降级原因回显；
  - 全程后台线程执行避免界面卡顿，本地仅在 `~/.myblog-markdown-importer.json` 记忆非敏感偏好（绝不落盘 Token/配对码）；支持文件夹多篇勾选批量导入；
  - **UX-09 批量结果、断点核对与仅重试失败项**：新增 `tools/markdown_import/batch.py`（`ImportState` / `BatchItemResult` / `ImportBatch`）与客户端 `load_item` / `import_item` / `reconcile_item` / `get_job` / `SafeImportError` 脱敏链路；建单前将幂等键与输入摘要原子落盘为同目录 `.<filename>.markdown-import-session.json` 断点，网络异常或重启后标记为 `UNKNOWN`（待核对）并优先查询原作业避免重复创建草稿；GUI 将「扫描/预检」与「导入结果」分离为独立列（切换或重扫不覆盖已确认结果），顶部实时汇总 `共 N 篇 · 成功 X · 失败 Y · 待核对 Z`，提供「打开/预览所选草稿」（含 `Enter` 快捷键）、「仅重试失败项 (N)」（复用冻结字段与幂等键、不重跑成功项或 AI）、「核对未知结果 (N)」与所选文章安全详情面板，所有日志、弹窗与保存的站点地址均做凭据脱敏；
  - 桌面端的 `html-embed` 导入需手动开启，默认不保存此开关；开启后禁用 AI 补全，封面从 Front Matter 读取。客户端预检与导入继续复用现有 API，不能绕过服务端权限、源码摘要和生产试导范围限制。
  - Windows 一键打包命令：`python -m PyInstaller --clean --noconfirm tools/markdown_import_gui.spec`（产物位于 `.gitignore` 忽略的 `dist/myblog-markdown-importer.exe`）；导入结果统一创建未发布草稿，绝不绕过发布校验。
- **浏览器扩展脚本（`tools/userscript/`，当前 `v1.0.8`，兼容 AdGuard / Tampermonkey / 脚本猫，重长期维护性）**：
  - 采用「声明式规则 `rules/sites.json`（34 组站点 / 46 条 `@match` 涵盖技术社区与党政政务媒体 + 多版式 `variants`）+ 模块化 `src/core/`（纯 JS SHA-256 兜底 / 三层抗改版提取与公式·代码块·复杂表格·人民网 `table.pci_c` 排版表拆解 / `GM_xmlhttpRequest`+`GM.xmlHttpRequest` 兼容客户端 / 闭模式 Shadow DOM 弹窗）+ 零依赖纯 Python 拼装脚本 `scripts/build_userscript.py`」架构，成品单文件输出至 `tools/userscript/myblog_markdown_importer.user.js`；
  - **AdGuard 深度兼容与安全交互**：后端 `job_asset_upload_view` 额外支持 **24 KiB 分片 Base64 JSON 上传**（彻底绕开 AdGuard `GM_xmlhttpRequest` 无法序列化 `FormData` 及单包 ~64 KiB 上限，合并后仍严格走精确大小与 SHA-256 校验）；`catalog` 透出当前令牌归属用户名与 AI 权限；AI 补全遵循「空框自动填充，非空字段绝不直接覆盖，提供采用覆盖/追加合并/恢复原值确认条」；父栏目选择器使用 `mode=parents&include_child_types=0` 轻量接口，全量容器在手（`containersOnly && !parentsHasMore`）时浏览器内存 0ms 瞬时过滤，并通过 `parentRequestSeq` 丢弃乱序响应、绝不覆盖用户输入；输出纯净正文不追加来源摘录尾注；
  - 提供免浏览器 Cookie 的只读安装/更新直链 `/api/markdown-import/userscript/myblog_markdown_importer.user.js`（`text/javascript`、`no-store`、`nosniff`），原生支持 **AdGuard「通过 URL 导入扩展」与自动检查更新**，并在后台 `/admin/markdown-import/tokens/` 提供一键复制直链、直接打开与本地下载入口；日常维护见 `说明书/operations/04_浏览器油猴导入脚本维护与适配指南.md`。

---

## 五、 核心验证方式

```bash
MYBLOG_ENV_FILE=.env.test /root/.virtualenvs/myblog-wagtail811/bin/python -B manage.py test \
  tests.test_content_ai tests.test_markdown_import_ai tests.test_markdown_import_parser \
  tests.test_markdown_import_integration tests.test_userscript_importer --keepdb --noinput
```

以上命令仅用于 AI 与 Markdown 导入模块的定向回归。运行全量测试时，统一使用[总入口第二节](../README.md)的完整隔离命令，不复用定向测试的 `--keepdb` 库。
