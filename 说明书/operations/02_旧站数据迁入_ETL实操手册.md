# 02 · 旧站数据迁入（ETL）实操手册

> **适用范围**：经单独授权，从旧生产站 `wagtailblog3` 只读导出，再将数据幂等迁入指定的 `myblog` 目标。旧演练中的主机、路径和 `.env.staging` 不是当前默认目标。
> **工具入口**：`scripts/migrate_from_wagtailblog3.py` 与 `scripts/etl_wagtailblog3/`（`remote_export.py`、`transformer.py`、`loader.py`）。

---

## 一、 四道安全与数据一致性护栏（P0-2/P0-3 已落地）

1. **只读抽取与 SSH 主机指纹校验**：`remote_export.py` 强制启用 `StrictHostKeyChecking=yes` + `known_hosts` 与 `mktemp -d`，仅从旧站已发布版本（不回退草稿）导出 v2 快照，并生成 SHA-256 清单核验。
2. **三端目标成套锁定（防串库写脏）**：`loader.py` 同时核验 PostgreSQL 库名、MongoDB 库名与 `ProtectedRustFSStorage` 桶名成套匹配，严禁写入 `myblog_dev`（已移除 `--allow-dev`）。
3. **三阶段严格建树与权限保真（`Pass 1 → Pass 1.5 → Pass 2`）**：
   - 原本无访问限制的旧站公开文章，迁入后保持所有人公开可读；
   - 草稿、草稿祖先子树、未核准用户组映射或缺少口令的受限页整支保留为草稿，绝不意外公开；
   - 已核准的受限页在 `Pass 1.5` 先落库 `PageViewRestriction` 再发布，其引用媒体保持 `RESTRICTED` 不泄漏。
4. **双重幂等与内容哈希全量对账**：
   - 依赖 `OperationResult` 与 MongoDB `operation_id` 实现同快照零新增纯重放；
   - `reconcile_target()` 对账页面数、Mongo `content_field_versions` 载荷 SHA-256、指针完整度、RustFS 物理文件、站内断链与受限媒体零泄漏（`leaked_restricted_only_assets == 0`）。

---

## 二、 导出、预检、导入和对账

**历史暂存环境已下线。** 新一轮迁入先核对源主机、快照目录和获批的 PostgreSQL、MongoDB、RustFS 三个目标。不要重建旧 `.env.staging` 来照抄历史命令，也不要用 `myblog_dev` 作为正式导入目标。

```bash
cd /mnt/f/openclaw/workspace/wagtail/myblog
PY=/root/.virtualenvs/myblog-wagtail811/bin/python
SNAPSHOT_DIR=/path/to/approved/v2-snapshot

# 1. 只读导出：先显式配置并核对 WB3_SSH_HOST、WB3_REMOTE_DIR 和 known_hosts 指纹。
: "${WB3_SSH_HOST:?请确认旧站主机}" "${WB3_REMOTE_DIR:?请确认旧站项目目录}"
"$PY" -B scripts/migrate_from_wagtailblog3.py --export --snapshot-dir "$SNAPSHOT_DIR"

# 2. 开发环境预检：不写入目标库，报告写入快照目录。
MYBLOG_ENV_FILE=.env.test DJANGO_SETTINGS_MODULE=myblog.settings.dev \
  "$PY" -B scripts/migrate_from_wagtailblog3.py --dry-run --snapshot-dir "$SNAPSHOT_DIR"
```

3. **正式导入**：查看预检报告并备份获批目标后，再在该目标的明确配置下用 `--apply --snapshot-dir "$SNAPSHOT_DIR" --batch-id "$BATCH_ID"`。同一快照重复执行时使用同一已确认的批次号；预检不等于授权落库。
4. **对账**：用同一目标配置及相同快照、批次，改用 `--reconcile`，核对页面、MongoDB 哈希、断链与受限资产。`--apply` 和 `--reconcile` 不沿用上面开发预检的配置。

---

## 三、 已知暂存数据记录与验证测试

- 历史暂存演练曾验证 `2,434` 条 Mongo 指针无缺失、无哈希错误、无断链。这是历史快照结果，不代表当前生产状态；历史异常见[原推进计划](../archive/myblog_上线前待办梳理与分步推进计划_2026-11-27.md)。
- 回归测试：沿用[总入口第二节](../README.md)的完整隔离测试命令，保留独立的 PostgreSQL 测试库、MongoDB 测试库、Redis 实例和专用测试桶，仅将测试目标 `tests` 换成 `tests.test_phase2_etl_migration`。不要使用指向 `myblog_dev` 的 MongoDB 配置运行此模块。
