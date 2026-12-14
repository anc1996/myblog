# myblog 当前未完成事项与上线推进路线图（唯一待办总表）

> **更新日期**：2026-12-14
> **规则**：全项目所有“还没做、待验证、准备上线再做”的事项**只维护在这 1 份文件**。每完成一项立即划掉并同步到对应 `architecture/` 或 `operations/` 活文档。

---

- [x] **Wagtail 8.1.1 隔离验证**：Django 6.1.3 下 `manage.py test tests` 813 项通过，浏览器实测超管、编辑和受限作者复制，核对了副本正文和子树。测试库没有待执行迁移。
- [x] **Wagtail 8.1.1 已部署（2026-12-14）**：代码 `55bcde7`，生产无待执行迁移。浏览器验证后台评论分页、有子页和叶页的复制表单、公式与交互文章；私有媒体审计无异常。复制写入、排期和别名在隔离库验证，未在生产操作文章。

## 一、 正式上线切站前必做（P0，当前仅剩上线期实操）

*(说明：早期规划的 P0-1 公开权限收口、P0-2 ETL 安全护栏、P0-3 三库联合备份恢复演练、P0-4 原生生产配置，以及旧站《二十大报告》1 处无效本地截图清理均已完成并推送至 `origin/main`。)*
*(2026-12-02 更新：`192.168.20.5:6060` 纯局域网生产环境已完成以 `myblog_staging` 为源的三库全量克隆、最小权限四角色建库、`CONTENT_AI_ENCRYPTION_KEYS` 密钥轮换、`setup_author_roles`、`init_ai_prompt_presets`、`collectstatic`、Nginx + uWSGI + `myblog.service` 上线及 Range 206/416 流式实测；以下 P0 仅在未来切公网 HTTPS 时适用。)*

- [x] **1. 局域网原生生产环境部署、密钥初始化与三库全量克隆（`192.168.20.5:6060`，2026-12-02 已完成）**
  - 独立 Conda 环境 `/root/anaconda3/envs/myblog-production`、`myblog_prod` 最小权限四角色 + MongoDB `myblog_prod` + RustFS `myblog-prod`（公有只读）+ Redis DB 5；
  - 已完成 `CONTENT_AI_ENCRYPTION_KEYS` 生产密钥轮换、`setup_author_roles`、`init_ai_prompt_presets --with-bindings`、`collectstatic`、`reconcile_cross_storage --audit`（1,269 页 0 异常）与 `myblog.service` + Nginx `:6060` 流式 Range `206/416` 实测；
  - 已清空旧 Markdown 导入 Token/配对码（按需在生产后台重新生成）并删除 `staging_admin`。
- [ ] **2. 公网 HTTPS 化（如未来对外网开放时执行）**
  - 配置域名与 TLS 证书，将 `/etc/myblog/.env.production` 中 `DJANGO_SECURE_SSL_REDIRECT` / `SESSION_COOKIE_SECURE` / `CSRF_COOKIE_SECURE` / `SECURE_HSTS_SECONDS` 切回 HTTPS 强校验；
  - 按需评估是否收紧 RustFS 私有桶并配置内网 S3 SigV4 代理 + `USE_X_ACCEL_REDIRECT=True`。

---

## 二、 运营与体验收尾（P1，上线前后陆续补齐）

页面列表「更多」菜单的评论与分析入口、两页之间的单篇跳转与返回链接已实现，无数据库改动。当前实现见 [内容发现、检索与互动治理实现](architecture/02_内容发现_检索与互动治理实现.md)。

- [x] **博客正文图片原位缩放：开发站验收完成（2026-12-05）**
  - 《第七章 图形推理之常考规律》草稿已核对桌面拖动、手机尺寸操作和还原；点击图片仍打开原全屏灯箱。上线只更新静态资源与模板，不涉及数据库迁移或草稿发布。

- [x] **第二期 · 公共代码演练场（Python / JavaScript / HTML，前后台统一，2026-12-09 已同步生产 `192.168.20.5:6060` 并交付）**
  - 零数据库迁移、零页面类型硬编码，复用既有 `CustomCodeBlock(mode="runner")`；接入离线 `ace-builds@1.45.2` 与 `pyodide@314.0.8`（CPython 3.14 标准库，按需懒加载），建立「受限引导页 + 原型链锁死专用 Worker + 独立 HTML 沙箱」三层浏览器纯本地隔离；
  - 已通过隔离库 60 项定向回归测试、`sync_vendor_assets.py check`（14/14）、生产 `ManifestStaticFilesStorage` 临时 `collectstatic` 演练、独立 `reviewer` 审查并修复全部 P0/P1/P2 问题，以及 Playwright 真实 Chromium 桌面/手机浅深双主题与 Wagtail 后台移动/软删除实测；
  - **生产部署状态**：已完成 6 个 Pyodide 运行时文件同步至 `/var/lib/myblog/embed-runtime/pyodide/314.0.8/`、`collectstatic`（`/var/lib/myblog/staticfiles/`）与 `myblog.service` 重启，线上全部沙箱/WASM/Ace 端点与安全响应头均已核验通过（无需数据库迁移、未改 Nginx 与生产库数据）；同批已修复后台 `markdown_block`（Vditor）主工作区全屏显示与侧栏联动并同步生产。现行实现见 [03 · 前台设计系统与富媒体积木实现](architecture/03_前台设计系统与富媒体积木实现.md)。

- [x] **全站详情页系列章节连读与本地已读进度（B 级，2026-12-10 已同步生产 `192.168.20.5:6060`）**
  - 零数据库迁移、零新表、零页面类型硬编码；基于 Wagtail 页面树同父级 `PublishedSearchDocument` 公开投影（2–60 篇完整展示，`(authored_on, page_id)` 正序与上下篇一致），栏目索引父页显示「本栏连读」、文章容器父页显示「本系列」，严格隔离草稿/预览/回收/别名/受限页与跨站访问；
  - 桌面左栏复用于三栏版心（`has-left`/`no-left` 与 `has-toc`/`no-toc` 解耦，双内容合行双 Tab、无目录仅系列直出面板），手机 `390×844` 复用单入口与原生 `<dialog>` 抽屉（已修复边界双滚动条），文末与上下篇收束为无框单行连读区；已读进度仅存去重 base36 `page_id`（`myblog:detail-read:v1:<site_id>`，千篇约 7 KB），支持跨标签同步、原地内联二次确认清空与坏数据保护；
  - 已通过 WSL2 `wagtailblog-test`（Django 5.2.8 / Wagtail 8.0）`check`、`makemigrations --check --dry-run`、54 项定向与关联回归测试、`myblog_dev` 只读 `EXPLAIN (ANALYZE, BUFFERS)`（`0.653 ms`）及 Playwright 真实 Chromium 桌面/`390×844` 浅深双主题与双模式（有目录+系列 / 无目录仅系列）实测；生产环境（Django 6.1 / Wagtail 8.1）已通过 `manage.py check`、`collectstatic --noinput`（更新 3 份静态资产）、`myblog.service` 重启及线上真实多章节文章与哈希静态资源 HTTP 200 核验（无数据库迁移）。现行实现见 [02 · 内容发现、检索与互动治理实现](architecture/02_内容发现_检索与互动治理实现.md) 与 [03 · 前台设计系统与富媒体积木实现](architecture/03_前台设计系统与富媒体积木实现.md)。

- [ ] **交互式 HTML：整章开发试导与正式使用**
  - **草稿私有媒体隔离代码已落地并完成生产实测（2026-12-10，零迁移）**：已实现公私双桶前缀路由（`p/o/` 原图 + `p/r/` 确定性派生图）、独立私桶探针（`.myblog-private-media-sentinel`）、媒体网关运行态鉴权（`ETag 304` + `X-Accel-Buffering: yes` + ≤2 MiB 不关数据库连接）、`BlogPageAdapter` 网关地址统一、受保护发布/撤稿锁与 `reconcile_cross_storage --audit-private-media`、以及 `scripts/backup_restore_drill.py` V2 双桶备份恢复演练（详见 [01 · 核心架构与多库存储实现](architecture/01_核心架构与多库存储实现.md)、[04 · 会员体系、权限隔离与安全边界](architecture/04_会员体系_权限隔离与安全边界.md) 与 [01 · 原生部署与三库联合备份恢复指南](operations/01_原生部署与三库联合备份恢复指南.md)）；
  - **生产全链路实测通过（2026-12-10，真实浏览器 + 服务端）**：生产环境 `/etc/myblog/.env.production` 已配置 `S3_PRIVATE_BUCKET=myblog-prod-private`、`MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=1`、`MYBLOG_HTML_EMBED_PUBLIC_ENABLED=1`；在 `测试页`（`1263`，`show_in_menus=False`）下以受保护草稿 `Page 1295`（`Rev 1425`，含真实私有原图 `p/o/...`、派生图 `157` `p/r/...` 及已审核 `2025_yuanzui_3d.html`）实测完整生命周期：草稿态直链私桶与网关匿名均 `403`（`private, no-store`）、草稿前台 `404`、超管预览 `200` 且展开交互 iframe 后渲染 `692×320` 画布；发布后匿名访问 `200`（交互画布 `620×320`，`1440px` 无溢出）、网关原图/派生图 `200`（`private, no-cache, must-revalidate` + `ETag`）且 `If-None-Match` `304`；撤稿下线后持旧 `ETag` 请求立即收回为 `403`（`private, no-store`）、前台 `404`；收尾 `reconcile_cross_storage --audit-private-media` 全部异常数组为空 `[]`（`Page 1295` 保留为未发布草稿，未开启 `MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE` 的 HTTP `markdown_import` 129 图特批导入另按既定范围边界控制）。
  - 圆锥开发草稿已验证源码入库和可操作预览；2026-12-07 开发草稿 `4584` 已验证整章正文、129 张图片和 2 个已审核演示通过客户端导入；其余 17 处为当时的待审核占位。2026-12-07 新建完整开发草稿 `4585`（修订 `5513`），核对 19 份源码摘要、129 张图片加载与 19 个隔离框，实测桌面例题 22 和手机例题 11 的放大交互；保留旧草稿。正式发布与生产启用另行审批。

- [ ] **存量文章 Markdown 排版整理**
  - 按 [Markdown 文章排版规范](operations/05_Markdown文章排版规范.md) 先试排、核对原文与预览，再按获批的批次处理；「公文材料」父页与非「行测」子树不改正文。
  - 分开验收共享渲染器和生产文章修订；未确认的公式、已有草稿或发布冲突单列复核，不覆盖原版。
  - `《年龄问题》`（线上 `Page 1143` `Rev 1316` 与 `Page 1257` `Rev 1315`）已于 2026-12-10 经数据库正文扫描与 Chromium 真实渲染复核：旧版遗留的多余 `$$` 已在 `Rev 1316` 修复，当前线上分别渲染 72 / 53 个 KaTeX 节点、0 个 `.katex-error`、0 处多余 `$$` 残留，无需再修改正文。

- [x] **博客 AI 元数据：已上线并经用户确认定稿（2026-12-10，剩余两套模板维持 v2 无需继续修改）**
  - **已上线**：`ac876d0` 已推送并部署，线上静态清单已使用新版 AI 编辑器脚本。开发环境的独立数据库全量回归 **742 项通过**；实现与过程分别见 [AI 实现手册](architecture/05_AI创作助手与Markdown导入实现.md) 和[归档方案](archive/2026-12-08_博客AI元数据生成改进方案.md)。
  - **已验证**：生产默认文本模型已切换为 `gemini-3.5-flash-lite`，使用 v2 模板复测，朱德纪念讲话生成 200 字简介及 7 个正文可核对的标签，《第九章》生成 271 字简介及 3 个标签，选材覆盖 8/8 节；只生成建议，没有修改文章。
  - **样本扩大（2026-12-09）**：抽取 11 篇生产已发布文章，只生成建议。清洗后 74,790 字符的《十五五规划纲要》，在当前配置及另用 16,000 字符预算试算时均覆盖 82/82 个分段；分段覆盖不是逐条事实核验。
  - **模板调整**：「理论学习文库」生产模板升至 v5，改简介与标签提示词；使用提交 `ac876d0` 的独立源码读取生产模板复测两篇理论文章，各跑两次，中心术语均列第一，4 次简介均完整且未超 300 字；工作区另有一次重写仍未通过、按规则留空的记录。完整不代表每个表述都准确，仍需对照正文。「政治要件与重要部署」「公文材料与行测学习」仍保留 v2：候选版会混淆讲话与报道，或不能稳定选出章节后半的考点。三套模板仍需手选，不变更栏目绑定。
  - **代码跟进（`c23ee41`，仅后端）**：修复超长单行富文本、补齐数字编号小节的标签复核、加强讲话标题体裁提示；未加入词频阈值。固定文章修订与生产模板做前后对照：《生态环境法典》提取从 0 到 136,952 字符，仍有未读取内容，该样本不生成摘要；《几何问题》一次对照从 0 到 3 个标签。讲话和对应报道的成功请求均保持原文体裁；有一次报道请求超时，留空后重试成功。开发环境定向回归 108 项、发版前独立库全量回归 749 项均通过。生产同步只需重启 `myblog.service`，不涉及数据库迁移、模板变更或静态文件收集。
  - **定稿确认（2026-12-10）**：用户已确认剩余两套生产模板（维持 v2）与当前 AI 辅助效果无需继续修改，本项收口关闭；生成结果日常仍按人工对照原文后采纳使用。

*(说明：以下功能均已开发验收：测试隔离与全量回归、前端视觉收尾与 404/500 中文化、AI 创作助手第 1–3 期与全站 AI 标签词库去噪、音视频 4GB 零 OOM 流式 Range 206 + 四格式字幕/歌词 + 8 MiB 分片断点续传 + 配额护栏 + 后台「音视频中心」三栏工作台、社交媒体 14 平台自动图标识别与数据分析漏斗抽屉修复、Windows 桌面 Markdown 导入 `.exe` 动态字段/AI 模板/批量导入升级、AdGuard/油猴浏览器扩展脚本 `v1.0.5` 与专门维护手册、以及层级列表平层默认 / `?view=children` 文章下钻子列表 / 跨族嵌套与 C 级受限作者权限收口。)*

- [x] **0. 层级列表平层默认、文章下钻子列表（`?view=children`）与跨族嵌套扩展（2026-12-03 已实施并验收）**
  - 零新表、零迁移；全站 `*IndexPage` 默认平层、平层搜索一键含下级切换与 `popstate` 恢复、卡片 `direct_child_count` `>` 下钻与纯只读 `?view=children` 统一视图、正文双入口、`GuidePage`/`PortfolioIndexPage`/`ProjectPage` 与 `BlogPage` 跨族嵌套及多类型标签、以及 C 级受限作者全链路权限与回收站锁顺序加固均已落地；
  - 已通过 WSL2（Django 5.2.8 + Wagtail 8.0）82 项定向及关联回归测试、Playwright 桌面与 `390x844` 手机浅/深双主题渲染验收；现行实现已并入 [architecture/02_内容发现_检索与互动治理实现.md](architecture/02_内容发现_检索与互动治理实现.md) 与 [architecture/04_会员体系_权限隔离与安全边界.md](architecture/04_会员体系_权限隔离与安全边界.md)，原设计方案已归档至 [archive/层级列表平层默认与文章下钻子列表设计方案.md](archive/层级列表平层默认与文章下钻子列表设计方案.md)。

- [ ] **1. 数据分析定时结算与真实流量验收（原第 9 步）**
  - [x] 已配置并启用 `myblog-analytics-settle.timer` / `myblog-analytics-settle.service`（每日 `02:15` 自动运行 `settle_analytics`，已手工触发实测通过）；
  - [ ] 待在真实多日访问流量与批量告警/排行快照数据下观察后台 `/admin/analytics/alerts/`、`/admin/analytics/rankings/` 及 `discovery/query.py` 检索排序耗时。
- [ ] **2. 跨设备真机与手工交互补测（原第 7 步）**
  - 真实 iPhone / iPad Safari 与桌面 Firefox 实测站内 MP3/MP4 音视频播放、进度条拖动、视频 CC 字幕切换与音频同步字幕/歌词面板；
  - 后台手工测试 StreamField 积木复制/拖动排序、栏目 `header_layout` 与首页 `masthead_layout` 切换；已预览首页 `visual_banner` 的桌面和 390px 手机明暗样式，后台切换仍待补测。
  - 临时在测试文章开启受控访客评论，走一遍“游客昵称 + 图形验证码 + 禁外链 + 日配额”。
- [x] **3. 原生备份脚本适配与生产每周定时备份（2026-12-02 已完成）**
  - `scripts/backup_restore_drill.py` 已支持 `--backend auto|native|docker`、`--backup-root` + `--keep-last` 轮转与恢复演练管理员覆写；已完成首次 `myblog_prod` 原生备份 + 隔离恢复演练（`passed=true`）并启用 `myblog-backup.timer`（每周日 `03:15`，新备份成功后自动清理旧备份，仅保留最近 1 份）。

---

## 三、 远期按需扩展与本地临时产物清理（P2，不急着做）

- [ ] **远期可选功能（按实际需求决定是否立项）**：
  - **近期候选（2026-12-10 用户认可立项方向，待设计排期）**：`/u/<username>/` 公开会员个人主页、读者自助申请成为作者；
  - 交互式 HTML 共享引擎抽离（如 `/var/lib/myblog/embed-runtime/spatial-3d/v1/` 公共 3D 渲染库，不进 Git 仓库；`/embed-runtime/` 底座与 CSP 白名单已就绪）；
  - **暂缓（先放着，暂不实施）**：第三方登录（GitHub / 微信等）、访客自定义多套色板（当前暂不需要）。
  - *(已明确不做移除项：SMTP 邮箱验证与找回密码、站内音视频转码与 HLS 切片播放。)*
- [x] **本地临时产物与冗余数据库清理（2026-12-02 ～ 2026-12-03 已完成）**：
  - 已在完成生产首份三库冷备及恢复演练后，彻底清理 `process_artifacts/`、`output/`、`.env.staging`、`myblog_staging`（PG / Mongo / RustFS / Redis DB 2）、过时的 `myblog_test`（PG / Mongo / RustFS `myblog-test` / Redis DB 11）以及 MySQL 中所有 `myblog_*` 库；
  - 当前全机仅保留生产 `myblog_prod`（`myblog-prod` / Redis DB 5）与唯一非生产库 `myblog_dev`（`myblog-dev` / Redis DB 9，外加 `manage.py test` 自动单测空库 `test_myblog`）。
