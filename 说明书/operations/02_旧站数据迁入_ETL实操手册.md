# 02 · 旧站数据迁入（ETL）实操手册

> **适用范围**：将旧生产站 `wagtailblog3`（`192.168.20.2:/home/source/Django/wagtail/wagtailblog3`）数据幂等迁入新站 `myblog`。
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

## 二、 标准 4 步搬家命令

```bash
# 1. 从旧站只读导出 v2 快照（需提前在 known_hosts 注册 192.168.20.2 指纹）
python scripts/migrate_from_wagtailblog3.py --export --output-dir <快照目录>

# 2. 零写入预检（检查格式、缺失图片、父子树与权限映射）
MYBLOG_ENV_FILE=.env.staging python scripts/migrate_from_wagtailblog3.py --dry-run --snapshot <快照目录>

# 3. 幂等导入至目标库（绝不指向 myblog_dev）
MYBLOG_ENV_FILE=.env.staging python scripts/migrate_from_wagtailblog3.py --apply --snapshot <快照目录>

# 4. 全量数量、Mongo SHA-256 哈希、断链与受限资产对账
MYBLOG_ENV_FILE=.env.staging python scripts/migrate_from_wagtailblog3.py --reconcile --snapshot <快照目录>
```

---

## 三、 已知暂存数据记录与验证测试

- 暂存演练（`.env.staging`）对账已通过：`2,434` 条 Mongo 指针零缺失/零哈希错误/零断链；
- 已知 2 条旧站历史数据记录：
  1. 《二十大：在中国共产党第二十次全国代表大会上的报告》（旧 `page_id=448` / 暂存 `page_id=328`）正文含 1 条旧站 Typora 未上传本地截图路径 `20大报告.assets/image-20240313230657968.png`（上线前按需决定忽略或手工补图）；
  2. 旧评论 `25` 因父评论已删除而被自动折叠挂入根评论 `23`（属预期保护）。
- 回归测试：`MYBLOG_ENV_FILE=.env.test python -B manage.py test tests.test_phase2_etl_migration --noinput`。
