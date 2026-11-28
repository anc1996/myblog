# myblog 全站 AI 创作助手与多页面内容生成架构方案（RFC）

> **文档状态**：`【第 1 期已落地验收；第 2–3 期未实施】`（2026-11-28 已落地 `content_ai` 第 1 期后端底座、加密渠道与 SSRF IP 钉死防护、超管路由工作台、10 套预置模板、三类页面适配器、后台 AI 助手抽屉、`WAGTAIL_AUTOSAVE_INTERVAL=0` 与 `markdown_import` 共享引擎兼容，完成独立 `reviewer` 红队复核与全套 P1/P2 安全并发加固、49 项自动化回归、`.env.local`/`.env.staging` 迁移及真实浏览器浅/深双主题与 390px 窄屏验收；待连接真实第三方上游网关实测 `gemini-3.8-flash-tiered`）
> **编制日期**：2026-11-28  
> **协作评审说明**：由 `sol`（`gpt-6.2-sol`）完成初版源码级架构提案与 3 项关键争议梳理；随后结合 Wagtail 8.1 本机源码（`autosave`、`AbstractImage.description`、`VditorMarkdownWidget`）、现有 `markdown_import/ai/` 驱动及用户提供的 New API 渠道配置参考图，补充完成了数据库渠道加密、SSRF（服务端请求伪造）防护、上游 `/v1/models` 动态发现与站点路由收敛设计。

---

## 一、 目标与背景：为什么建 `content_ai`，而不是装 `wagtail-ai`？

### 1.1 业务目标
让作者在 `myblog` 后台创作**技术博客（`BlogPage`）、实操指南（`GuidePage`）、项目作品（`ProjectPage`）以及未来任意新增的 `XxPage`** 时，都能像使用成熟的现代 CMS 一样获得三大 AI 辅助能力：
1. **元数据智能生成**：基于当前正文（包括 5 万–10 万字超长文与多种积木组合），按不同文体/栏目模板一键生成标题、简介/摘要、对齐全站词库的标签、SEO 描述以及指南难度/时长；
2. **辅助作者写文章**：支持按写作模板生成文章大纲骨架、局部段落润色/扩写/精简/纠错（对比确认后回填）以及发布前结构体检；
3. **图片辅助注释**：在媒体库上传/编辑图片，或文章正文插图时，结合图片画面与上下文自动生成中文标题、无障碍 Alt 与图注（Caption）。

同时坚守三条铁律：**绝不引入第二套保存/发布流程、绝不静默覆盖作者原文或自动发布、桌面端 Markdown 导入工具与后台编辑器共用同一套 AI 底座和模板**。

### 1.2 旧站 `wagtailblog3` 源码核对结论
只读核对 `wagtailblog3/apps/content_ai/models.py`、`apps/blog/ai_metadata*.py` 与 `static/blog/js/ai_blog_metadata.js`：
- **值得保留的优点**：
  1. 只读浏览器当前未保存的编辑器内容，先预览、再由作者确认回填，不触碰底层发布数据；
  2. 用 Wagtail Snippet 管理多套可启用/停用的提示词模板（旧站沉淀了政务新闻、理论学习、政治要件、公文行测、数据库、网络运维、系统运维、AI 应用 8 套实用模板）；
  3. 强制 `store=False` 与严格 JSON Schema 输出。
- **不能照搬的 4 处差异**：
  1. 旧站把路由、模型与 JS 全部硬编码在 `BlogPage`（如 `/admin/blog/ai/...`、`#id_intro`），无法复用于 `GuidePage`、`ProjectPage` 与未来 `XxPage`；
  2. `myblog` 的 `BlogPage.intro` 和 `body` 都是 **MongoDB 外置 `StreamField`**（PostgreSQL 行留空数组，`intro` 仅允许 `rich_text` / `markdown`），而 `GuidePage` / `ProjectPage` 的简介是 PostgreSQL 普通 `TextField`（名为 `summary`），全站共用 SEO 描述字段名为 `search_description`；此外 `BlogPage` 允许嵌套在另一篇 `BlogPage` 下，直属父页不一定是栏目页；
  3. 旧站仅做前 24,000 字符硬截断，10 万字长文会丢掉后半篇；而 `myblog` 在 `myblog/apps/markdown_import/ai/` 已做好 10 万字四区采样、脱敏、三级降级和本地兜底；
  4. 旧站每次写文章都要手工从下拉框找模板，且改提示词直接在原行覆盖，缺少“按栏目自动预选”与“版本记录”。

### 1.3 生态评估：为什么不安装 `wagtail-ai`（`v3.1.1`），而借鉴 WordPress 7.0 三层思路？
- **评估 `wagtail-ai`（2026-08 最新 `v3.1.1`）**：
  - 能力错位：偏向单字段小工具（`AITitleFieldPanel`、`AIDescriptionFieldPanel`、Draftail 续写），**不提供**按栏目切换的多套结构化提示词模板、全站标签词库对齐、MongoDB 外置 `StreamField` 回填、`GuidePage` 专属字段和 10 万字四区采样；
  - 升级脆弱：3.x 在 PyPI 仍标为 Alpha，两年内底层连续换了 3 套驱动（`LangChain` → `llm` → `django-ai-core` + `any-llm`），且整块覆盖 Wagtail 内核 `panels/*.html` 模板，未来 Wagtail 8.2/9.0 升级维护风险高；
  - 改动量对比：装了它仍要为你的核心需求重写全部业务层，还会多出一套配置与重型依赖；不装它、直接把咱们已经跑通的 `markdown_import/ai/` 升格为全站共享 `content_ai`，总代码量更小、升级风险最低。
- **借鉴 WordPress 7.0（2026-05）三层架构思想**：
  - WordPress 7.0 将 CMS AI 拆分为 **统一连接器（AI Client）+ 能力注册表（Abilities API）+ 人类把关的编辑器集成（AI drafts, a person ships）**，且关闭 AI 时整站 100% 正常运行。我们将这套理念直接映射到 Django/Wagtail 原生机制，零新增重型中间件。

---

## 二、 三层可扩展架构设计

```text
┌──────────────────────────────────────────────────────────────────────────┐
│ 第 3 层：后台交互层（Wagtail 原生扩展点，不覆盖内核面板模板）                │
│   页面编辑页 AI 助手抽屉（元数据 / 写作 / 体检） | 媒体库 & 插图 AI 注释   │
│   超管「AI 渠道管理」与「站点 AI 设置」页面（配置域名/密钥/拉取与勾选模型） │
│   桌面端 Markdown 导入工具（共用同一套模板、渠道配置与 AI 引擎）           │
└──────────────────────────────────┬───────────────────────────────────────┘
                                   │ 仅提交未保存纯文本快照 / 受权图片 ID
┌──────────────────────────────────▼───────────────────────────────────────┐
│ 第 2 层：能力注册表与模板层（content_ai，零硬编码具体 Page 类）             │
│   - AIAuthoringRegistry：各 App 自注册页面适配器（可读块、可回填字段、校验） │
│   - 能力键：metadata / outline / rewrite_selection / structure_check /    │
│            image_annotation                                              │
│   - AIPromptTemplate（Snippet） + AIPromptBinding（栏目/类型/站点绑定）   │
│   - 统一纯文本提取器 + 10万字四区采样 + 脱敏 + 三级降级 + 本地确定性兜底    │
└──────────────────────────────────┬───────────────────────────────────────┘
                                   │ 标准化 LLMRequest / VisionRequest
┌──────────────────────────────────▼───────────────────────────────────────┐
│ 第 1 层：渠道路由与 Provider 连接器层（content_ai/engine/）                │
│   - AIChannel（Fernet 加密存密钥）+ AIServiceSettings（文本/视觉路由解耦）  │
│   - network_guard.py：URL 标准化 + SSRF 防护 + 禁 3xx 重定向窃密           │
│   - 上游 GET /models 动态拉取 + 真实单模型最小调用连通性测试                │
│   - OpenAISDKProvider (openai>=2.x) / HttpxProvider（显式配置，惰性加载）  │
│   - 强制 store=False、关闭 SDK 内置重试、全局开关默认关闭、零依赖安全退化   │
└──────────────────────────────────────────────────────────────────────────┘
```

### 2.1 第 1 层：后台 AI 渠道管理、动态拉取模型与 Provider 连接器层

借鉴 New API「编辑渠道」的简洁配置体验，同时针对博客 CMS 场景**去掉不必要的网关复杂项、强化密钥安全与防内网探测（SSRF）**：让超级管理员直接在 Wagtail 后台填写自定义 API 域名与密钥、一键拉取上游模型列表、勾选启用模型并在下拉列表里指定站点默认模型，**无需每次登录服务器改 `.env` 或重启 Django**。

#### (1) 数据模型拆分：渠道池（`AIChannel`）与站点路由（`AIServiceSettings`）解耦
之所以拆成两张轻表，是因为站长通常会同时配置多个上游（例如自建中转站、第三方聚合站、本机 Ollama），每个上游下又有十几个模型；拆开后，维护渠道与切换当前使用的模型互不干扰：

1. **`AIChannel`（AI 上游渠道，仅超级管理员可见与维护）**
   - `name`：渠道显示名称（唯一，如 `cpa gemini`、`本地 Ollama`）；
   - `provider_type`：上游协议类型，一期支持 `openai_compatible`（统一覆盖 New API、CPA、OpenAI、DeepSeek、智谱、OpenRouter、Ollama、vLLM 等全部 OpenAI 兼容网关），预留枚举字段以便未来扩展原生 Anthropic / Google GenAI 驱动而无需改表；
   - `driver`：底层驱动（`openai_sdk` 或 `httpx`，默认 `openai_sdk`）；
   - `protocol_mode`：OpenAI 兼容接口模式（`chat_completions` / `chat_json_object` / `responses`，默认 `chat_completions`，单渠道独立选择，适配不同聚合网关的支持差异）；
   - `base_url`：自定义 API 域名/基础地址（如 `https://www.studytop.top`，提示不填尾部斜杠与 `/v1`；保存时自动规范化并剥离手误填写的末尾 `/` 或 `/v1`，避免拼出 `/v1/v1/models`）；
   - `api_path_prefix`：可选路径前缀（默认 `/v1`，绝大多数网关不用改；若对接非标准路径如 `/coding/v1` 或 `/api/paas/v4` 可按需覆写）；
   - `encrypted_api_key`：经 `Fernet`（一种带防篡改校验的对称加密算法）加密后的密文，**数据库绝不存明文密钥**；
   - `api_key_hint`：脱敏尾号提示（如 `sk-••••9f2a`），仅用于编辑页展示“当前已保存密钥”；
   - `models`（JSON 列表）：该渠道已勾选/手动启用的模型 ID 列表（如 `["gemini-3.8-flash-tiered", "gemini-4-hydrogen"]`）；
   - `discovered_models`（JSON 列表）与 `models_synced_at`：缓存最近一次「从上游获取」拉回的模型全集与同步时间，方便在后台搜索勾选而不用每次打开页面都反复请求上游；
   - `allow_store_false`（默认 `True`）、`timeout_seconds`（默认 `15`，范围 `3..60`）、`max_input_chars`（默认 `16000`，范围 `2000..120000`）、`is_active`（一键启停开关）；
   - `last_tested_at` / `last_test_status` / `last_test_message`：记录最近一次真实连通性测试的时间、结果与脱敏摘要。
   - **审计防泄漏铁律**：`AIChannel` **严禁混入 Wagtail `RevisionMixin`**，在 `repr()`、日志、导出和 Django/Wagtail 管理日志中均严格剔除 `encrypted_api_key` 与明文密钥，防止密钥意外写入历史版本表或操作日志。

2. **`AIServiceSettings`（站点 AI 总开关与模型路由，Wagtail `BaseSiteSetting`，仅超管可改）**
   - `ai_enabled`（Boolean，默认 `False`）：站点 AI 功能总开关（一票否决；关闭时绝不触发任何付费外发，即使环境变量里配了旧密钥）；
   - **纯文本默认路由（第 1–2 期生效）**：`text_channel`（外键指向 `AIChannel`，`on_delete=SET_NULL`）+ `text_model`（从所选渠道的 `models` 列表级联下拉选择，例如选 `cpa gemini` 下的 `gemini-3.8-flash-tiered`）；
   - **视觉识图默认路由（第 3 期生效）**：`vision_enabled`（默认 `False`）+ `vision_channel`（外键 `SET_NULL`）+ `vision_model`（同样级联下拉选择，与纯文本彻底解耦）；
   - **未来扩展预留（零迁移升级）**：`AIPromptTemplate` 预留可选的 `override_channel` + `override_model`（默认留空，继承站点默认文本模型；未来可实现“普通标签提取用快模型、深度润色用旗舰模型”）；
   - **与环境变量的优先级与防漂移原则**：
     1. 若 `ai_enabled=False`：全站禁用外发，元数据能力自动走本地确定性兜底；
     2. 若 `ai_enabled=True` 且已选定启用中的数据库渠道与模型：以**数据库配置为准**（桌面端 `markdown_import` 调服务端接口时自动共享同一配置，一处设置全站生效）；
     3. 若 `ai_enabled=True` 但尚未配置数据库渠道：允许兼容回退读取服务端环境变量 `CONTENT_AI_*` / `MARKDOWN_IMPORT_AI_*`（平滑过渡既有本地开发与 CLI 测试）；
     4. **绝不静默跨渠道漂移**：当前渠道故障/限流时，直接返回错误或切到本地确定性兜底，**绝不偷偷把站长文章转发给另一个未选中的第三方渠道**。

#### (2) 数据库密钥加密存储与轮换方案（零明文落库）
- **加密引擎**：复用当前 `wagtailblog-test` 环境已安装的 `cryptography`（`45.0.7`，第 1 期同步写入 `requirements.txt`）中的 `cryptography.fernet.MultiFernet`（支持同时配置多把主密钥：第一把用于新加密，旧密钥仍可解密历史密文，实现零停机轮换）；
- **主密钥注入**：由服务端环境变量 `CONTENT_AI_ENCRYPTION_KEYS`（逗号分隔的 1 把或多把 Fernet Key）提供；提供管理命令 `python manage.py generate_ai_encryption_key` 生成合规密钥，以及 `python manage.py rotate_ai_channel_keys` 一键重加密所有渠道密钥；
- **Fail-Closed 保护**：生产环境（`DEBUG=False`）若未配置合法 `CONTENT_AI_ENCRYPTION_KEYS`，任何保存/读取加密密钥的操作必须明确报错阻断，**绝不偷偷退回 Django `SECRET_KEY`**（避免未来轮换 `SECRET_KEY` 导致已存 AI 密钥全部无法解密）；
- **后台表单交互（借鉴参考图并进一步收紧泄密面）**：
  - 编辑已有渠道时，API 密钥输入框始终保持为空白密码框，占位符明确提示 **「留空以保留现有密钥」**；
  - 表单下方仅只读展示 **「当前密钥：已加密保存（尾号 `...9f2a`）」**；
  - **刻意不提供“显示/复制明文密钥”按钮**：相比专用 API 网关，博客 CMS 后台更应防 XSS、录屏与肩窥泄密；如需更换密钥直接覆盖输入新值保存即可；
  - **备份提醒**：PostgreSQL 备份只含密文，`CONTENT_AI_ENCRYPTION_KEYS` 必须与数据库备份分开安全保存（同步记录在 `infra/README.md`）。

#### (3) 自定义域名与「从上游获取模型」的交互及 SSRF 安全防线
参考 New API 渠道编辑器的实用按钮，精简出博客站长真正高频使用的核心操作（剔除“透传请求头/请求体、用户分组、模型重定向、WebSocket”等网关级复杂功能，守住 YAGNI）：
1. **「从上游获取模型」按钮**：
   - 参考图中“获取模型时使用渠道已保存的连接配置”的严谨做法，接口 `POST /admin/content-ai/channels/<id>/fetch-models/` **只认已落库并校验过的渠道 ID**（不接受前端随意传入未保存 URL + Key 充当通用 SSRF 跳板；新建渠道时提示「请先保存渠道，再一键拉取上游模型」或提供「保存并拉取」）；
   - 请求 `{base_url}{api_path_prefix}/models`，流式读取响应并设硬上限（连接超时 `5s`、总超时 `10s`、响应体上限 `2 MB`）；
   - 兼容解析 OpenAI 标准 `{"data": [{"id": "..."}]}` 及常见兼容结构 `{"models": [...]}`，清洗去重排序后缓存至 `discovered_models`，界面提供**关键字搜索 + 复选框多选 + 已选模型标签片（Chips）+ 清空**；
   - **手工输入兜底**：如果某些小众中转站未开放 `/v1/models`（返回 404/405/501），不阻断使用，站长可直接在输入框手填模型名（如 `gemini-3.8-flash-tiered`）并加入启用列表。
2. **「测试选中模型」按钮**：
   - 健康检查或 `/models` 返回 200 不等于聊天接口可用；点击测试时，服务端按当前渠道配置的 `protocol_mode` 向指定单个模型发出极简测试请求（`max_output_tokens=16`、`store=False`），实测返回耗时（ms）并精确提示失败原因（401 密钥无效 / 404 模型不存在 / 协议模式不兼容建议改选 `chat_completions` / 不支持 `store=False` / 超时）。
3. **SSRF（服务端请求伪造）全链路硬防线（`content_ai/engine/network_guard.py`）**：
   - 因为 `base_url` 可由超管自定义，必须防止误填或恶意地址探测服务器内网与云主机元数据服务；
   - **协议限制**：默认仅允许 `https://`；只有服务端环境变量显式开启 `CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS=1`（并配合 `CONTENT_AI_ALLOWED_PRIVATE_CIDRS`，例如局域网自建 New API / Ollama 所需的 `127.0.0.0/8,192.168.0.0/16`）时，才允许访问指定的私有局域网 `http://` 端点；
   - **永久禁区**：无论是否开启私网开关，永久拒绝链路本地与云元数据地址（`169.254.0.0/16`、`fe80::/10`）、`0.0.0.0/8`、组播地址及非 `http/https` 协议；
   - **防 DNS Rebinding（域名重绑定）与 3xx 重定向窃密**：发包前解析并校验目标全部 IP，且**强制关闭 HTTP 自动重定向（`follow_redirects=False`）**——杜绝恶意站点用 302 把请求转发至内网或将 `Authorization: Bearer <key>` 泄漏到第三方域名。

#### (4) 隐私红线与第三方 SDK 隔离
- 每次外发请求强制携带 `store=False`；若渠道关闭 `allow_store_false` 或上游拒绝该隐私参数，直接拒绝外发（绝不去掉 `store=False` 重试）；同时提醒站长自行核对所选第三方中转站自身的数据留存与日志策略；
- 第三方库（`openai`、`httpx`）仅在 `content_ai/engine/` 内惰性导入，关闭 SDK 内置重试（`max_retries=0`）；以后升级 SDK 或扩展新协议，只需改 Provider 适配器并跑离线契约测试，上层页面与模板零改动；
- 严禁在代码、迁移或前端模板中写死任何具体域名、API Key 或模型名（包括拟用的 `gemini-3.8-flash-tiered`）。

### 2.2 第 2 层：`AIAuthoringRegistry` 跨页面注册表与模板体系

#### (1) 共享层零硬编码：页面适配器协议
与现有 `DiscoveryRegistry` 一致，每个业务 App 在自己的 `apps.py` 注册一个轻量 `AIPageAdapter`（约 15–25 行）：

| 页面类型 | 注册键 | 参与分析的文本来源 | 一期可建议与回填字段 | 二期写作辅助支持 |
| --- | --- | --- | --- | --- |
| `BlogPage` | `blog_page` | 严格以 `body` 全积木实时纯文本为主（已有 `title` 仅作可选参考，**绝不拿旧 `intro` 循环生成新 `intro`**） | `title`、`intro`（严格基于正文 `body` 生成；空时一键插单块，非空对比复制）、`tags`、`search_description` | 大纲骨架、局部段落改写、发布前体检 |
| `GuidePage` | `guide_page` | 严格以 `body`（含导读/步骤/FAQ）实时纯文本为主 | `title`、`summary`（严格基于正文 `body` 生成）、`tags`、`search_description`、`difficulty`（3 档枚举）、`estimated_minutes`（正整数） | 同上（大纲可含步骤结构建议） |
| `ProjectPage` | `project_page` | 严格以 `body`（含技术栈/仓库）实时纯文本为主 | `title`、`summary`（严格基于正文 `body` 生成）、`tags`、`search_description` | 同上 |
| 未来 `XxPage` | `xx_page` | 适配器自声明 | 适配器自声明可回填字段与校验函数 | 注册即自动获得后台 AI 助手 |

- 共享层只认注册表和服务端解析出的具体页面类型；**未注册页面不显示 AI 入口**；模板只能调整写作风格和提示语，不能越权扩大页面适配器允许的写入字段（例如绝不改 `slug`、`authored_on`、`topic`、`authors`、`project_status` 或发布状态）。

#### (2) 提示词模板模型与栏目继承（精简且严谨，防过度设计）
新增两张轻表，注册为 Wagtail Snippet（由管理员维护，普通作者只读拉取可用列表）：

1. **`AIPromptTemplate`（提示词模板）**
   - 核心字段：
     - `template_key`（稳定英文标识，如 `gov_exam_notes`、`db_tech_tutorial`，用于幂等预置与绑定引用）；
     - `ability_key`（适用能力，如 `metadata` / `outline` / `rewrite_selection` / `image_annotation`）；
     - `name`（展示名）、`description`（适用场景说明）；
     - `system_persona`（角色与文风总指令，如“严谨机关公文风”、“硬核工程手册风”，限 2,000 字）；
     - `field_prompts`（JSONField，按字段键配置细分提示词，例如 `{"title": "...", "summary": "...", "tags": "...", "extra": "..."}`——彻底摆脱旧站写死 3 个字段列的局限，未来新增 `XxPage` 专属字段零迁移！）；
     - `is_active`（启用开关；支持软停用，不物理删正在被引用的模板）；
     - `version`（正整数版本号：每当 `system_persona` 或 `field_prompts` 发生修改，在 `save()` 事务中原子递增版本号，响应中带回 `template_key + version` 便于追踪效果）；
     - `override_channel` / `override_model`（均可选、默认留空；留空时自动继承 `AIServiceSettings` 的全站默认文本路由，预留给未来“不同文体按需指定更强/更快模型”的零迁移扩展能力）；
     - `created_by` / `updated_by` / `created_at` / `updated_at`。
   - **YAGNI 精简说明**：个人/中小站点不强行建多行不可变快照历史表（避免后台列表充斥几十条历史版本），采用“单模板行 + 版本号自增 + Wagtail 原生审计日志（`RevisionMixin` 可按需开启）”即可兼顾可追溯与好管理。

2. **`AIPromptBinding`（栏目 / 类型默认模板绑定）**
   - 核心字段：`site`、`ability_key`、`scope_type`（`column` 栏目 / `page_type` 页面类型 / `site_default` 站点兜底）、`column_page`（可空外键指向 `wagtailcore.Page`）、`page_content_type`（可空外键指向 `ContentType`）、`template`（指向 `AIPromptTemplate`）。
   - 数据库条件唯一约束保证同一 `(site, ability_key, scope_type, target)` 只有一条有效绑定。
   - **三层自动套用优先级（打开编辑页自动预选，作者仍可手动下拉改选）**：
     1. **最近有效祖先栏目绑定**：顺着当前页面的 `path` 祖先链向上查找（天然兼容 `BlogPage` 嵌套子文章与多级子栏目，严禁越过当前站点根页，跳过已回收和别名页）；一次 SQL 查询取回候选绑定，不逐层 N+1 查库；
     2. **页面类型默认绑定**（例如 `GuidePage` 默认套用《技术实操指南》、`ProjectPage` 默认套用《开源项目介绍》）；
     3. **站点通用默认绑定** → 若未配置则回退**内置默认规则**。
   - 界面上明确提示“已按栏目【公文材料 / 行测】自动选中模板：公文材料与行测学习（v1）”，让作者一眼明白为什么套用这套模板。

#### (3) 一期预置 10 套开箱即用模板（幂等管理命令初始化，不覆盖人工修改）
保留你旧站最熟悉的 8 套生产场景模板，再补齐指南与项目 2 套专属模板：
1. `gov_news`：政务新闻与通知公告
2. `theory_study`：理论学习文库
3. `political_key`：政治要件与重要部署
4. `gov_exam_notes`：公文材料与行测学习
5. `tech_database`：数据库技术教程
6. `tech_network`：网络工具与网络运维
7. `tech_sysops`：系统运维与开发工具
8. `tech_ai`：人工智能技术与应用
9. `guide_practical`：技术实操指南（默认绑定 `GuidePage`）
10. `project_showcase`：开源项目与作品介绍（默认绑定 `ProjectPage`）

#### (4) 与 `markdown_import` 共用底座的平滑重构
- 将 `myblog/apps/markdown_import/ai/` 中的协议、错误类、SDK/HTTPX 驱动和 `StratifiedDigestBuilder` 抽入 `content_ai/engine/`；
- `markdown_import/ai/` 保留薄转发兼容层，确保既有 CLI/GUI 导入客户端与全部 110+ 项导入测试零破坏；
- 桌面导入工具下一步也可直接按目标父栏目自动命中 `AIPromptBinding` 的提示词模板；
- 顺手修补 `sol` 审计出的 2 个现存边界小漏洞：未传有效 `parent_id` 时禁止直接调付费 AI 建议接口；全站词库为空且 `allow_new_tags=False` 时严格返回空标签而非放行模型自由造词。

---

## 三、 多积木纯文本提取、10 万字超长文与 Wagtail 8.1 编辑器方案

### 3.1 多积木 `body` 如何只提取干净的文字信息？
文章 `body` 由多种 StreamField 积木混合而成，绝不直接发送原始 HTML、CSS、Base64 或 RustFS 对象键。建立统一的**结构化纯文本提取规则**（前端采集轻量快照 + 服务端复用 `content_blocks` 的 `extract_text()` 语义归一化）：

| 积木类型 | 提取策略 | 丢弃的噪声 |
| --- | --- | --- |
| `markdown`（Vditor） | 读取 Vditor 实时状态（`getState()`），保留标题层级与段落文本 | 图片 Base64/URL、超长围栏代码体 |
| `rich_text`（Draftail） | 提取纯文本段落与标题 | 所有 HTML 标签、样式属性、内部 embed ID |
| `step` / `lead` / `faq` / `tip` | 提取标题、步骤名、问答与纯文本正文 | 卡片容器 HTML |
| `code` / `mermaid` | 仅保留「语言 / 图表标题 + 前 8 行签名或核心节点」 | 大段重复代码与绘图样式代码 |
| `table` | 仅保留「表头 + 前 5 行示例」并标注总行数 | 几百行明细数据 |
| `image` / `audio` / `video` / `attachment` | 仅保留标题、图注或文件名 | 二进制内容、RustFS 键与网关 URL |
| 未知自定义积木 | 安全跳过并记入 `skipped_blocks` 统计，绝不报错 | — |

### 3.2 超长文章（5 万–10 万+字）防爆上下文窗口与四道防线
1. **入口体积防线**：后端接口先限制请求体大小、积木数量、嵌套深度与单块长度，防止异常大包拖垮内存；
2. **自适应预算 + 四区结构采样**：
   - 根据模型配置的上下文窗口，扣除系统提示词、JSON Schema、候选标签词库与输出预留后，得出安全正文预算 `B`（默认 `16,000` 字符，可按模型能力配置）；
   - 全文经敏感信息脱敏（抹除 `sk-...`、`ghp_...`、带密码连接串、Base64）后，按 **目录大纲 20% + 开篇背景 30% + 中段跨章节均匀轮转 30% + 结尾总结 20%** 采样（无标题文章按位置均匀切段），确保 10 万字文章头中尾关键信息都不丢；
3. **三级折半自动降级**：仅当上游明确返回 `context_limit` / `payload_too_large` 时，基于同一份提取文本按 `B → B/2 → B/4` 自动重试（总计最多 3 次调用，整次请求设硬超时上限）；遇 `429` 限流、隐私拒绝或不确定是否已计费的超时，**绝不盲目重试**；
4. **本地确定性兜底**：当 AI 关闭、限流或上游不可用时，元数据能力自动切到本地算法（首标题/文件名提取标题、代表段摘取摘要、jieba + 站内词库真实命中排序提标签、按步骤数和字数粗估指南时长），响应显式标注 `source="local"` 与原因，**绝不把本地规则或空结果伪装成 AI 生成**。

### 3.3 Wagtail 8.1 编辑器交互与关键争议裁决
- **无侵入挂载方式**：通过 Wagtail 原生 `insert_editor_js` 在编辑页顶部栏注入「AI 创作助手」按钮，点击滑出轻量右侧抽屉（样式归口 `admin-workbench.css`，自动适配 Wagtail 浅/深色后台，**零覆盖 Wagtail 内核面板模板**）。
- **争议 1 裁决（`BlogPage.intro` StreamField 回填安全边界）**：
  - `BlogPage.intro`（以及 `GuidePage`/`ProjectPage` 的 `summary`）**严格基于屏幕当前正文 `body` 内容提炼生成**，不依赖旧简介，避免循环自引或空简介无内容；
  - 一期当 `BlogPage.intro` **为空**时，支持勾选后自动添加一个 `markdown` 块并经 Vditor `setState()` 写入简介（与现有 `blog/import_adapter.py` 格式一致）；
  - 当 `BlogPage.intro` **非空**（可能包含作者手写多块或图文）时，一期默认仅展示「对比预览 + 一键复制」，绝不清空覆盖原块，防误丢块或改坏块 ID；二期再开放“指定替换某一块”。
- **争议 3 裁决（只读屏幕实时内容 + 关闭 Wagtail 8.1 自动保存草稿）**：
  - 始终**只读当前屏幕编辑器的实时内存内容**生成标题、简介/摘要与标签，绝不回读 MongoDB 正式稿，也不在 AI 请求阶段写入数据库；
  - **显式关闭 Wagtail 8.1 自动保存草稿**：经核对本机 Wagtail 8.1 源码（`wagtail/admin/views/pages/edit.py:428`），默认 `WAGTAIL_AUTOSAVE_INTERVAL = 500`（500ms 触发一次）；由于 Wagtail 草稿保存是**全量写入新 Revision 与完整 MongoDB 正文快照**（而非 Git 增量保存），开启自动保存会产生大量无用草稿版本与存储膨胀；
  - 因此在第 1 期统一在 `myblog/settings/base.py` 配置 **`WAGTAIL_AUTOSAVE_INTERVAL = 0`**（关闭后台自动保存，保留 `w-unsaved` 离开页面未保存提醒），使 AI 采纳回填后严格停留在浏览器当前编辑态——**作者不点「保存草稿 / 发布」就绝不产生任何数据库 Revision 或 MongoDB 快照**，且抽屉内仍提供「撤销本次回填」一键还原，刷新页面即可丢弃未保存回填。

---

## 四、 完整三期功能蓝图与扩展亮点

### 第 1 期：统一底座 + 提示词模板体系 + 多页面元数据生成（优先实施）
- 在 `myblog/settings/base.py` 显式关闭 Wagtail 自动保存草稿（`WAGTAIL_AUTOSAVE_INTERVAL = 0`），防全量保存产生冗余草稿与 MongoDB 快照；
- 抽出 `content_ai/engine/`（兼容保留 `markdown_import/ai/` 入口）并落地 `network_guard.py` SSRF 防护与 `Fernet` 密钥加密模块（同步将 `cryptography` 写入 `requirements.txt`）；
- 建立仅超管可见的 **`AIChannel` 渠道管理**（自定义域名、留空保留加密密钥、从上游 `/v1/models` 动态拉取与多选/手填模型、单模型连通性测试）与 **`AIServiceSettings` 站点设置**（总开关、下拉选定纯文本默认渠道与模型、预留视觉模型槽位）；
- 建立 `AIPromptTemplate`、`AIPromptBinding` Snippet 与 10 套预置模板命令；
- 实现 `AIAuthoringRegistry` 并为 `BlogPage`、`GuidePage`、`ProjectPage` 注册适配器；
- 后台编辑页「AI 助手抽屉」：自动命中栏目/类型模板、显示命中依据、支持**临时补充一句微调指令**（如“标题不超过 22 字、偏机关公文风”，不用去改后台模板）、支持逐项勾选回填与一键撤销；
- 标签建议明确区分 **「站内已有规范标签」** 与 **「AI 建议新词」**（默认只采纳站内已有标签，防止标签库爆炸；管理员可按需开启允许新词）。

### 第 2 期：辅助作者写文章（编辑器写作搭档）
1. **按模板生成大纲 / 文章骨架**：新建空白文章时，选择写作模板（如“行测题型复盘”、“故障排查复盘”、“实操指南”、“项目介绍”）+ 输入主题或零散要点，生成带二级/三级标题的 Markdown 或允许积木骨架，预览确认后插入 `body`；
2. **局部段落辅助改写**：针对 Vditor Markdown 当前选区或单个文本块，支持「润色表达 / 精简压缩 / 扩写补充 / 改严谨公文或技术语气 / 纠错别字 / 转为 Markdown 表格或要点列表」；以 **「原文 vs 建议稿」双栏对比**呈现，作者逐项确认替换，不跨块破坏媒体引用；
3. **发布前结构体检（只读建议）**：本地先做零成本规则检查（标题层级跳级、空章节、缺少简介/标签/封面、指南缺少步骤），AI 补充逻辑连贯性与可读性建议；仅作参考，不阻断也不绕过现有发布校验。

### 第 3 期：图片 AI 辅助注释（视觉多模态能力）
1. **媒体库单图注释**：在 `CustomImage` 上传/编辑页提供「AI 生成标题与 Alt 描述」按钮，确认后回填原生 `title` 与 Wagtail 8.1 已自带的 `description` 字段（**零数据库迁移**，RichText 插图默认读取 `description` 作为 Alt）；
2. **文章正文插图上下文注释**：针对正文中的 `CustomImageBlock`，将压缩后的图片 + 图片前后各 ~300 字正文发给视觉模型，生成贴合当前文章语境的 `caption`（图注）与 `alt_text`（仅修改本次引用块，**绝不修改全站共享素材或影响历史文章**）；支持区分“信息图”与“纯装饰图（确认留空 Alt）”；
3. **私有媒体安全链**：服务端核验对象权限 → 打开私有 RustFS 流或校验后的当次上传文件 → Pillow 校验格式/尺寸/防解压炸弹、自动旋转归正、剥离 EXIF/GPS、缩放至最长边 ≤ 1024px 轻量 JPEG/WebP 内存字节 → 内联发给已批准的视觉模型（**不发原图、不发 RustFS 键、不发网关/签名 URL、不落盘缓存**）；`RESTRICTED` 受限图片默认禁止外发，外发前需用户二次确认。

---

## 五、 权限、安全与轻量化限流（守住 YAGNI 底线）

1. **双层权限隔离（超管管通道、作者用助手）**：
   - **渠道与站点路由（最高权限）**：`AIChannel` 增删改查、上游模型拉取、连通性测试及 `AIServiceSettings` **严格限定仅限超级管理员（`is_superuser=True`）**，普通编辑与作者不可见、不可调、不可读任何 API 地址或密钥状态；
   - **细粒度对象权限（非超管作者也能安全用）**：
   - 必须通过后台登录态 + CSRF + 自定义权限（`content_ai.use_ai_assistant` / `content_ai.manage_prompt_templates`）；
   - 编辑已有页面校验 `page.permissions_for_user(user).can_edit()`、编辑锁、排除回收站与别名；新建页面校验父页 `can_add_subpage()` 与页面树约束；
   - 图片注释校验集合 `add` / 实例 `change` 或文章页编辑 + 媒体读取权；`is_staff` 或知道图片 UUID 不等于可外发。
2. **提示词注入隔离**：文章正文与图中文字统一作为不可信数据区块送入模型，响应按本地 JSON Schema 与类型枚举严格校验后以纯文本展示，前端严禁 `innerHTML` 渲染未转义的 AI 返回文本。
3. **轻量 Redis 频次与日额度限流**（复用现有 Redis，不建复杂财务账表）：
   - 单用户每分钟请求上限（文本默认 5 次/分、视觉默认 2 次/分）+ 同用户同能力单在途防连点锁 + 站点每日总调用次数上限；
   - Redis 不可用时禁止付费外发（自动退回本地兜底或提示稍后重试）；
   - 日志仅记录能力名、模型别名、模板版本、耗时、token 用量与错误类别，**严禁记录正文原文、图片数据、提示词全文或 API 密钥**。

---

## 六、 验收标准与分期交付计划

| 期数 | 核心交付物 | 验收门槛 |
| --- | --- | --- |
| **第 1 期** | `content_ai` 应用、共享 `engine/`、`AIChannel` 加密渠道管理与上游 `/models` 拉取、`AIServiceSettings` 路由、`AIPromptTemplate`/`AIPromptBinding`、10 套预置模板、`BlogPage`/`GuidePage`/`ProjectPage` 适配器、后台 AI 抽屉、`WAGTAIL_AUTOSAVE_INTERVAL=0` 与 `markdown_import` 兼容层 | 1) 渠道管理：Fernet 加密落库（数据库无明文）、编辑留空保留原密钥、无明文回显、SSRF/云元数据/3xx 重定向拦截、`/models` 动态拉取与手工填模型、连通性测试及非超管越权拦截全部单测通过；2) 多页面扩展：三类页面 + 1 个测试用虚拟第 4 类 `XxPage` 零共享层改代码跑通，关闭自动保存后采纳回填不写库；3) 栏目继承、10 万字采样与三级降级、词库空集边界全部通过；4) Playwright 真浏览器验证渠道配置、拉取选模、抽屉预览/勾选回填/空 `intro` 插入/非空保护/撤销回填及浅深色后台；5) `markdown_import` 既有测试全绿、`requirements.txt` 同步纳入 `cryptography`。 |
| **第 2 期** | 大纲骨架生成、局部段落改写 Diff 对比、发布前结构体检 | 选区改写前后 Diff 清晰、可拒绝/撤销、不破坏相邻积木与媒体引用；体检不阻断发布流程。 |
| **第 3 期** | 媒体库与正文插图视觉注释（Pillow 安全预处理 + 视觉模型解耦配置） | 受限图默认拦截、EXIF 剥离与缩放单测通过、正文图注不污染共享素材、未配视觉模型时零报错。 |

---

## 七、 明确不做项（防过度设计边界）

- 不安装 `wagtail-ai`、`django-ai-core`、`any-llm` 或重型向量数据库；
- 不把博客后台做成完整 API 网关（不做多渠道权重负载均衡、模型重定向映射、请求头自由透传、多租户计费分组、WebSocket 代理或明文密钥前端查看/复制）；
- 不引入独立消息队列（Celery/RabbitMQ）或第二套草稿/发布/MongoDB 写入路径；
- 不提供全自动无人值守批量改稿/自动发布功能；
- 不在日志或数据库保存外部模型原始对话历史。
