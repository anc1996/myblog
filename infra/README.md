# myblog 基础设施服务与部署模板说明

> **2026-12-10 现网现状**：`192.168.20.5` 已稳定运行全套本机原生 systemd 基础服务（PostgreSQL 18.7 / MongoDB 9.0.8 / Redis 8.12.0 / RustFS 1.0.4）与 `myblog.service`（`http://192.168.20.5:6060/`）。日常启停、四库对照表、双桶隔离与三库联合备份恢复请直接查阅 [01 · 原生部署与三库联合备份恢复指南](../说明书/operations/01_原生部署与三库联合备份恢复指南.md)。

---

## 一、 目录定位与分工

本目录提供两套可复用的基础设施模板，**不含任何密钥或应用 Dockerfile**（Django/Wagtail 始终直接运行于独立 Python 虚拟环境）：

1. **`infra/compose.yaml`（可选本地容器底座模板）**：
   - 供新开发机快速拉起 4 个基础服务（`postgres:18.6-trixie`、`mongo:9.0.4`、`redis:8.10.3`、`rustfs:1.0.4`），配套辅助脚本 `scripts/fetch_postgres.py`、`scripts/fetch_rustfs.py` 与 `scripts/local_services.py`；
   - 若主机已运行原生 systemd 服务（如当前 `192.168.20.5`），切勿重复启动同端口容器。
2. **`infra/deploy/`（原生生产部署模板）**：
   - `nginx-myblog.conf.example`：Nginx 反向代理、`/static/` 静态托管、`/embed-runtime/` 沙箱只读运行时挂载（带 CORS/CORP 头）与 `/internal-rustfs/` `X-Accel-Redirect` 内部代理模板；
   - `myblog-uwsgi.ini.example` 与 `myblog.service.example`：uWSGI + systemd 进程守护模板，配合根目录 `.env.production.example` 使用（真实 `.env.production` 须置于 `/etc/myblog/` 并设 `0600` 权限，绝不提交 Git）。

---

## 二、 当前主机存储隔离总览（`192.168.20.5`）

| 环境 | PostgreSQL 18.7 | MongoDB 9.0.8 | RustFS 1.0.4 桶 | Redis 8.12.0 |
| :--- | :--- | :--- | :--- | :--- |
| **生产（`192.168.20.5:6060`）** | `myblog_prod` | `myblog_prod` | `myblog-prod`（公有读）+ `myblog-prod-private`（私有） | `DB 5`（`myblog_prod`） |
| **开发 / 测试** | `myblog_dev`（+ 自动单测空库 `test_myblog`） | `myblog_dev` | `myblog-dev` + `myblog-dev-private` | `DB 9`（`myblog:dev` / `myblog:test`） |

- 本地配置通过 `.env.local`（默认）或 `MYBLOG_ENV_FILE=.env.test` 加载（均在 `.gitignore` 中忽略），进程环境变量优先；
- 三库联合冷备与双桶 V2 隔离恢复演练统一由 `scripts/backup_restore_drill.py` 执行；早期容器切换过程留档见 [PostgreSQL 切换记录](../说明书/archive/myblog_PostgreSQL切换记录_2026-11-04.md)。