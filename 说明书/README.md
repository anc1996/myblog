# myblog 工程说明书

更新：2026-12-28

## 这份说明书怎么用

本目录只保留三类内容：

1. **`architecture/`**：当前代码真实怎么工作；
2. **`operations/`**：开发、验收、发布、维护时怎么操作；
3. **`ROADMAP.md`**：唯一的未完成事项和下一阶段需求清单。

早期方案、RFC 和过程稿放在 `archive/`，只用于查历史，不代表当前实现。

## 当前项目定位

`myblog` 是一个面向程序员和技术学习者的中文技术内容平台，当前包含：

- Wagtail 文章、指南和项目页面；
- PostgreSQL 内容发现投影与全文检索；
- MongoDB 不可变正文版本；
- Redis 缓存、限流和原子锁；
- RustFS 媒体存储；
- 文章阅读、收藏、复习和代码演练场；
- 评论审核与公开资格过滤；
- AI 创作助手和 Markdown 导入；
- PV、文章评价、精选、告警、榜单和运营分析；
- Wagtail 草稿、Revision、Workflow、发布和回收恢复。

产品方向：

> **让技术内容容易找到、容易读懂、容易复用、容易维护。**

## 当前完成状态

### 已完成并同步生产

- 第三期阅读、学习和创作体验 UX-01～UX-21；
- PostgreSQL 18、MongoDB、Redis、RustFS 生产架构；
- 统一公开资格过滤；
- 搜索、标签、作者、时间线、RSS/API；
- 评论治理、图形验证码和受控访客评论；
- AI 渠道池、元数据、大纲、改写、结构体检和图片辅助；
- Phase 2/3 性能优化；
- 匿名 HTML 双层缓存；
- PostgreSQL Trigram 搜索索引；
- 作者页缓存；
- 搜索视图代码瘦身与公共 HTTP 工具抽取。

性能基线和生产实测见：

- [路线图](ROADMAP.md)
- [交付记录与历史验收](operations/07_交付记录与历史验收查阅指南.md)

### 当前代码基线

```text
main @ 50f223418f1c930bdc062fb9ea9aa2cda2f79f02
生产入口：http://192.168.20.5:6060
```

## 文档导航

### 系统实现手册

- [核心架构与多库存储](architecture/01_核心架构与多库存储实现.md)
- [内容发现、检索与互动治理](architecture/02_内容发现_检索与互动治理实现.md)
- [前台设计系统与富媒体积木](architecture/03_前台设计系统与富媒体积木实现.md)
- [会员体系、权限隔离与安全边界](architecture/04_会员体系_权限隔离与安全边界.md)
- [AI 创作助手与 Markdown 导入](architecture/05_AI创作助手与Markdown导入实现.md)

### 操作与验收手册

- [部署与三库联合备份恢复](operations/01_原生部署与三库联合备份恢复指南.md)
- [旧站数据迁入](operations/02_旧站数据迁入_ETL实操手册.md)
- [前端 Vendor 离线资产](operations/03_前端Vendor离线资产管理指南.md)
- [浏览器油猴导入脚本](operations/04_浏览器油猴导入脚本维护与适配指南.md)
- [Markdown 文章排版规范](operations/05_Markdown文章排版规范.md)
- [产品体验评审与验收](operations/06_产品体验评审与验收指南.md)
- [交付记录与历史验收](operations/07_交付记录与历史验收查阅指南.md)
- [AI 文档排版和导入前检查](operations/08_AI文档排版规范与导入前检查提示词模板.md)
- [内容创建与后台维护](operations/09_内容创建与后台维护手册.md)
- [自动标签与相关文章实施设计](operations/10_自动标签与相关文章实施设计.md)

### 唯一待办清单

- [ROADMAP.md](ROADMAP.md)

## 常用检查命令

```bash
cd /mnt/f/openclaw/workspace/wagtail/myblog
py=/root/.virtualenvs/myblog-wagtail811/bin/python

MYBLOG_ENV_FILE=.env.test "$py" manage.py check
MYBLOG_ENV_FILE=.env.test "$py" manage.py makemigrations --check --dry-run
git diff --check
```

完整测试必须使用隔离测试数据库、Redis 和测试桶，不得连接生产资源。

## 重要边界

- 未经授权不迁移、不部署、不连接生产写接口；
- 不把 `.env`、Token、Cookie、私钥和本地凭据提交到仓库；
- 不读取或提交 `myblog/static/vendor/`；
- PostgreSQL/Wagtail 是发布权威；
- MongoDB 是不可变正文版本存储；
- Redis、搜索投影和缓存均可重建；
- SQL 回滚不会自动回滚 MongoDB 或 RustFS；
- 共享应用不得硬编码 `BlogPage`、`GuidePage`、`ProjectPage`；
- 前台详情页必须复用 `detail_shell.html`；
- 搜索和列表必须保留有界计数、Keyset 游标和公开资格过滤。
