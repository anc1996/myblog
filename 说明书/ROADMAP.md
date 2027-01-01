# myblog 路线图与唯一待办清单

更新：2027-01-01
入口：[说明书 README](README.md) · [交付记录](operations/07_交付记录与历史验收查阅指南.md)

## 一、当前产品方向

myblog 继续建设为：

> **中文程序员的可验证、可学习、可复用的工程实践网站。**

优先顺序：

1. 用户更快找到正确内容；
2. 用户更快判断文章是否值得读；
3. 文章之间形成简单、可靠的阅读路径；
4. 作者和管理员更容易维护内容；
5. 保持当前性能、权限和数据边界。

## 二、已完成项目

### 数据库交付检查

开发库已补齐 `discovery.0004`。交付前按[运维指南第四节](operations/01_原生部署与三库联合备份恢复指南.md)核对迁移和索引，生产库只在明确授权后加入检查。

### 阅读、学习与创作体验

AI 创作助手已增加按权限显示的运营总览入口，复用现有分析看板。

数学公式已接入 KaTeX 优先、MathJax 4 按需补充的渲染方式。上线前须按 [Vendor 指南](operations/03_前端Vendor离线资产管理指南.md)同步两个本地资源包，并验证正文、评论及 Markdown 分栏预览。

UX-01～UX-21 已完成，包含搜索、详情页、阅读中心、收藏、复习、评论、作者申请、代码演练场和交互式 HTML 编辑。

详细证据见 [operations/07](operations/07_交付记录与历史验收查阅指南.md)。

### 性能优化

Phase 0、Phase 2A/2B/2C、Phase 3A/3B/3C 已完成并同步生产：

- Django/Redis 匿名整页缓存；
- Nginx `uwsgi_cache`；
- 受控 purge；
- PostgreSQL Trigram GIN 搜索索引；
- API 缓存容错；
- MongoContentStore 双检锁；
- 前端资源按能力懒加载；
- 作者页双层缓存；
- 搜索视图和公共 HTTP 工具重构。

生产热命中实测：首页约 `0.36ms`，中文搜索约 `0.43ms`，英文搜索约 `0.37ms`，作者页约 `0.44ms`，文章详情约 `3.13ms`。

## 三、已完成的新需求（CONTENT-01 / CONTENT-02）

### CONTENT-01：自动标签建议

状态：**Stage A/B/C 已实现并通过独立复审（同步生产中）**
定级：B 级

- 自动建议最多显示 5 个；
- 正式文章标签不限制为 5 个；
- 只从已有标签词库建议；
- 不自动创建新标签；
- 作者可以接受或忽略；
- 发布后才进入公开搜索和标签页；
- 建议结果不写正式页面、不自动发布。

### CONTENT-02：相关文章候选

状态：**Stage A/B/C 已实现并通过独立复审（同步生产中）**
定级：B 级

- 后台最多显示 6 条候选；
- 前台最多显示 3 条相关文章；
- 使用同栏目、同标签、同作者、同类型和关键词规则；
- 显示可解释原因；
- 草稿、回收、别名、受限和跨站页面必须过滤；
- Blog/Project 第一阶段只实时计算候选；
- Guide 继续使用现有 `GuideRelatedPage`；
- 第一阶段不新增关系表；
- 忽略和撤销只存在于当前编辑会话。

已落地提交与关键文件：

- **Stage A（`ba45d36`）**：`discovery/contracts.py`、`discovery/registry.py`、`discovery/suggestion_contracts.py`、`discovery/tag_suggestions.py`、`discovery/related_candidates.py`、三个页面适配器及 `tests/test_content_suggestions.py`；
- **Stage B（`68b9f81`）**：`content_ai/suggestion_views.py`、`content_ai/wagtail_hooks.py`、`admin-content-suggestions.js`/`.css`（`CONTENT_AI_ASSET_VERSION = "20261228a"`）及前后端契约单测；
- **Stage C（`c1b2129`）**：`discovery/detail_navigation.py`、`content_blocks/rendering/detail.py`、`guides/models.py`、`_detail_right_sidebar.html` 及 `tests/test_detail_phase_a_sidebar.py`；
- **性能优化与生产 QA 修复（`ebd3907`）**：零改表零迁移；`discovery/related_candidates.py` 改用单表 `Exists` + 原生 `__iregex` 提前终止/trigram GIN 召回（再用 `eligible_docs` 严格复核）与 `WITH candidate_chunks AS MATERIALIZED` 单次 detoast `BIT_OR` 位掩码评分；`discovery/tag_suggestions.py` 增加无状态 Unicode 安全预过滤 `_is_safe_literal_prefilter()`；CSS 桌面 `>=50em` 避让 Wagtail 浮动「全部收起」按钮（顶部 `gap=20px`、`intersectionArea=0`）；JS 补充 `#id_tags` jQuery `change.contentSuggestions` 监听修复 `tagit ×` 删除未提示过期问题（`CONTENT_AI_ASSET_VERSION = "20261228b"`）。生产实测：核心 SQL[11]（12 词高频）`600.902 ms → 5.726 ms`（`104.9×`，低频 `754.7×`、无命中 `1,562.1×`），SQL[13] `893.661 ms → 17.124 ms`（`52.2×`，缓冲 `-98.7%`）；两条核心 SQL 合计 `1,494.563 ms → 22.850 ms`（`65.4×`，保持 100% 字面等价）；端到端 HTTP p50（12 词混合 + 4 标签，10 预热 + 100 顺序）`1,429.5 ms → 93.70 ms`（`15.3×`，p95 `102.17 ms`，0 错误），空快照 `37.84 ms`。

设计文件：

- [自动标签与相关文章实施设计](operations/10_自动标签与相关文章实施设计.md)
- [产品实施案例](../output/demo/auto-tag-related-content-case.md)

### CONTENT-03：轻量搜索增强

第一阶段只复用现有搜索：

- 不引入 Elasticsearch；
- 不引入向量数据库；
- 不引入 RAG；
- 不改变 `/search/` URL；
- 不改变现有分页、Keyset 游标和缓存；
- 已确认标签发布后进入现有搜索投影。

## 四、后续验收与技术债跟进

- [x] 媒体删除权限与引用保护修复：root 可在明确二次确认后强制删除被引用图片/文档；普通用户权限边界不变；阻断信息显示真实引用原因；删除时清理 `MediaReferenceRecord`，底层文件保留待对账；通过 `tests.test_media_force_delete`、`tests.test_s7_media_delivery`、`tests.test_media_studio_admin` 回归。
- [x] 评论富内容体验增强 Stage 1/2：公式 6 类示例、Mermaid 4 类示例、Emoji 现有分组面板、实时内容统计、预览加载/成功/失败状态和移动端工具栏横向滚动；保持评论 API、数据库、权限、审核与安全净化链路不变。
- [x] 统一列表标题与简介展示：搜索、标签、栏目和时间线列表使用安全的标题/简介 HTML 字段，支持行内代码与粗体，避免把 Markdown 反引号和强调标记原样显示；不改变原文、索引、分页和排序。

- [x] 生产后台真实 Chromium 验证 `admin-content-suggestions.js` 面板（`ebd3907`）：桌面 `1440×900` 顶部 `全部收起` 与 `获取/刷新建议` 净空 `20px` 无遮挡、手机 `390×844` 浅/深双主题无面板溢出、真实 `tagit ×` 删除标签立即弹出过期横幅并禁用采纳按钮、刷新后恢复、采纳追加无误报过期、零存储写入（注：生产库暂无 `GuidePage`/`ProjectPage` 实例，该两类已在隔离测试库 `65/65` 回归覆盖；手动滚到面板顶边贴近 Wagtail 顶栏时，Wagtail 自带浮动 `全部收起` 仍会停留在右上角，属原生布局行为）；
- [ ] 补测 Draftail/Vditor 复杂正文编辑实时快照与生产环境后续出现 `GuidePage`/`ProjectPage` 后的实页点测；
- [ ] 暗色模式静止态复拍详情页右侧栏与 `主题相近` 徽章（在无全站公告页或公告到期后核对推荐卡完整渲染）；
- [ ] 评估将 `discovery/detail_navigation.py` 中 `legacy=True` 且带 `request` 时的 `resolve_site_readonly()` 未知 Host 回退默认站行为统一收紧为严格 Host 匹配（独立小任务，不影响当前跨站候选隔离）；
- [ ] 若后续真实使用中需要固定置顶/永久排除推荐或统计相关点击率，再单独立项小型关系表（第一阶段保持零新表）。
- [x] 前端 CSS/JS 架构演进（F1–F6，已全部推送至 `origin/main`，**待生产部署**；详见 `architecture/03_前台设计系统与富媒体积木实现.md` 1.5–1.12 节）：F2 级联层序契约与静态门禁（`0bc7a3a`）；F3a/F3b 拆分 `myblog.css` `100,013 B → 52,187 B`（**-47.8%**，`d9539c2` / `a0c6f48`）；评论区富媒体按需补加载与 Mermaid 手机工具栏换行（`a04e414`）；F4a/F4b 拆分 `detail-layout.css` `88,925 B → 54,565 B`（**-38.6%**，`1563743` / `2a0f68d`）；F5a 移除首页冗余 `article.css` 并拆分 `reading.css`（`2c3b19f`）；F5c 学习模式按需门控 + `#review=` 动态补载 + 2 处既有 CSS 缺陷修复（`283a93a`）；F6 隔离站 16 页全量巡检（`0` 坏链、`0` 重复、`120/120` JS、`54/54` Django）通过。后续按需补测项：生产部署后复测 brotli / LCP / CLS / INP、带正文快照的真实 `GuidePage`/`ProjectPage` 内部积木样式与登录/正式 `404.html` 页。

## 五、运营与内容复核待办

- [ ] 《第九章》交互式 HTML 线上版本、修订和演示样本核对；
- [ ] 存量 Markdown 文章分批排版整理；
- [ ] 多日真实流量下观察分析告警、榜单和排序耗时；
- [ ] iPhone/iPad Safari 与桌面 Firefox 音视频实测；
- [ ] 后台 StreamField 复制、拖动、栏目布局切换补测；
- [ ] 测试文章完整走受控访客评论流程。

## 六、仅未来切公网时执行

- [ ] 域名和 TLS；
- [ ] HTTPS 强制跳转；
- [ ] Secure Cookie；
- [ ] HSTS；
- [ ] RustFS 私有桶和 SigV4 代理评估。

## 七、明确暂缓或不做

- 暂缓第三方登录；
- 暂缓访客多套色板；
- 不引入 Elasticsearch；
- 不引入向量数据库；
- 不引入 RAG；
- 不做远程在线代码执行；
- 不做 SMTP 邮件系统；
- 不做音视频转码/HLS；
- 不做完整考试系统；
- 不做复杂声望经济；
- 不做大量本地自动存稿；
- 不做微服务拆分；
- 不提前引入消息队列。
