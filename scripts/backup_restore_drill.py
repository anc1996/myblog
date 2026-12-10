"""
myblog 三端联合备份与隔离恢复演练工具（PostgreSQL 18 + MongoDB 9 + RustFS）。

设计原则：
1. 不将任何密码、Access Key 或 Secret 写入备份清单或 Git 追踪目录；
2. 备份默认写入未追踪目录 output/backups/<timestamp>/，按 SHA-256 校验落盘产物；
3. 恢复演练强制隔离目标库/桶，严禁覆盖 myblog_dev / myblog_staging / myblog_test / 生产库；
4. 恢复后执行三端交叉对账：PG 业务表计数、MongoDB 字段版本哈希、RustFS 存储键存在性。
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from dotenv import dotenv_values
import psycopg
from psycopg import sql
from pymongo import MongoClient

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

POSTGRES_CONTAINER = "myblog-services-postgres-1"
MONGO_CONTAINER = "myblog-services-mongo-1"
_BACKUP_VERSION = 2
_BACKUP_MANIFEST = "backup_manifest.json"
_DEFAULT_PRIVATE_DRILL_BUCKET = "myblog-private-drill-tmp"
_PRIVATE_BUCKET_SENTINEL = ".myblog-private-media-sentinel"
_STORAGE_KEY_COLUMNS = (
    ("media_library_customimage", "file"),
    ("media_library_customimage", "storage_key"),
    ("media_library_customrendition", "file"),
    ("media_library_customdocument", "storage_key"),
    ("media_library_audio", "storage_key"),
    ("media_library_video", "storage_key"),
    ("media_library_mediasubtitletrack", "storage_key"),
)
_FORBIDDEN_RESTORE_TARGETS = {
    "myblog_dev",
    "myblog-dev",
    "myblog_staging",
    "myblog-staging",
    "myblog_prod",
    "myblog-prod",
    "myblog_test",
    "myblog-test",
    "test_myblog",
    "test_myblog_staging",
    "postgres",
    "admin",
    "local",
    "config",
    "wagtailblog",
    "wagtailblog3",
}
_SAFE_DB_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{2,62}$")
_SAFE_BUCKET_IDENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
_VALID_BACKENDS = {"auto", "native", "docker"}
_NATIVE_BIN_CANDIDATES = {
    "pg_dump": ("/usr/lib/postgresql/18/bin/pg_dump", "/usr/bin/pg_dump", "/usr/local/bin/pg_dump"),
    "pg_restore": ("/usr/lib/postgresql/18/bin/pg_restore", "/usr/bin/pg_restore", "/usr/local/bin/pg_restore"),
    "mongodump": ("/usr/local/bin/mongodump", "/usr/bin/mongodump"),
    "mongorestore": ("/usr/local/bin/mongorestore", "/usr/bin/mongorestore"),
}


def _find_native_binary(name: str) -> str | None:
    """查找本机原生数据库备份/恢复工具路径，优先 PATH 与 PostgreSQL 18 安装目录。"""
    for cand in _NATIVE_BIN_CANDIDATES.get(name, ()):
        if Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return shutil.which(name)


def resolve_backend(backend: str = "auto") -> str:
    """解析执行模式：auto 自动在 native（本机直连）与 docker（旧容器模式）间选择。"""
    mode = (backend or "auto").strip().lower()
    if mode not in _VALID_BACKENDS:
        raise ValueError(f"不支持的 backend 模式: {backend!r}（仅允许 auto / native / docker）")
    if mode == "docker":
        return "docker"
    missing = [name for name in ("pg_dump", "pg_restore", "mongodump", "mongorestore") if not _find_native_binary(name)]
    if mode == "native":
        if missing:
            raise RuntimeError(f"native 模式缺少本机命令: {', '.join(missing)}")
        return "native"
    return "native" if not missing else "docker"


def load_env_config(env_file: Path | str) -> dict[str, str]:
    env_path = Path(env_file)
    if not env_path.is_absolute():
        env_path = ROOT_DIR / env_path
    if not env_path.is_file():
        raise FileNotFoundError(f"Env file not found: {env_path}")
    vals = dotenv_values(env_path, interpolate=False)
    return {str(k): str(v or "") for k, v in vals.items() if k}


def assert_safe_drill_targets(
    *,
    source_pg: str,
    source_mongo: str,
    source_bucket: str,
    target_pg: str,
    target_mongo: str,
    target_bucket: str,
    source_private_bucket: str = "",
    target_private_bucket: str | None = None,
) -> None:
    """Fail-Closed 隔离校验：演练恢复目标必须是非生产、非开发、非暂存、非源库的独立名称。"""
    for src_label, src_val, pattern in (
        ("source_pg", source_pg, _SAFE_DB_IDENT_RE),
        ("source_mongo", source_mongo, _SAFE_DB_IDENT_RE),
        ("source_bucket", source_bucket, _SAFE_BUCKET_IDENT_RE),
    ):
        src_clean = (src_val or "").strip()
        if not pattern.fullmatch(src_clean):
            raise ValueError(f"{src_label} ({src_val!r}) 包含非法字符或不符合标识符规范")

    _assert_source_buckets(source_bucket, source_private_bucket)
    source_buckets = {source_bucket, source_private_bucket}
    for label, val, pattern, protected in (
        ("target_pg", target_pg, _SAFE_DB_IDENT_RE, {source_pg.strip()}),
        ("target_mongo", target_mongo, _SAFE_DB_IDENT_RE, {source_mongo.strip()}),
        ("target_bucket", target_bucket, _SAFE_BUCKET_IDENT_RE, source_buckets),
        ("target_private_bucket", target_private_bucket, _SAFE_BUCKET_IDENT_RE, source_buckets | {target_bucket}),
    ):
        if label == "target_private_bucket" and val is None:
            continue
        if not pattern.fullmatch(val or ""):
            raise ValueError(f"{label} ({val!r}) 仅允许安全标识符字符，禁止连接串/URI/特殊字符")
        lower = val.lower()
        protected_lower = {p.lower() for p in protected if p}
        if lower in protected_lower:
            raise ValueError(f"{label} ({val}) 不得与源库、源桶或其他演练桶相同")
        if lower in _FORBIDDEN_RESTORE_TARGETS or "prod" in lower or "wagtailblog" in lower:
            raise ValueError(f"{label} ({val}) 命中受保护目标黑名单，拒绝覆盖恢复")
        if "drill" not in lower:
            raise ValueError(f"{label} ({val}) 必须显式包含 'drill' 标识以防止误写业务库")


def _assert_source_buckets(default: str, private: str) -> None:
    if not _SAFE_BUCKET_IDENT_RE.fullmatch(default):
        raise ValueError(f"S3_BUCKET ({default!r}) 不符合桶名规范")
    if private and (private == default or not _SAFE_BUCKET_IDENT_RE.fullmatch(private)):
        raise ValueError("S3_PRIVATE_BUCKET 必须是独立于 S3_BUCKET 的合法桶名")


def _s3_role(key: str) -> str:
    return "private" if key.startswith(("p/o/", "p/r/")) else "default"


def _s3_key_allowed_in_bucket(key: str, role: str) -> bool:
    # 应用用这个桶级探针验证匿名访问被拒绝；它不改变 SQL 媒体引用的前缀规则。
    return _s3_role(key) == role or (role == "private" and key == _PRIVATE_BUCKET_SENTINEL)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _safe_s3_rel_path(key: str) -> Path:
    """严格校验 S3 Key 映射为相对路径：拒绝空段、'.'、'..'、反斜杠、盘符及前导斜杠。"""
    raw = str(key or "")
    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise ValueError(f"不安全的 S3 对象键: {key!r}")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
        raise ValueError(f"S3 对象键包含越界或非法路径段: {key!r}")
    return Path(*parts)


def _resolve_under_base(base_dir: Path, rel_path: str | Path) -> Path:
    """校验路径严格落在 base_dir 之下的普通文件位置，拒绝越界与符号链接。"""
    base_resolved = base_dir.resolve()
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or "." in rel.parts or "\\" in str(rel_path):
        raise ValueError(f"非法的备份相对路径: {rel_path!r}")
    candidate = base_dir / rel
    # 逐层检查现存祖先与目标本身均不是符号链接
    cur = base_dir
    if cur.is_symlink():
        raise ValueError(f"备份根目录不允许为符号链接: {cur}")
    for part in rel.parts:
        cur = cur / part
        if cur.exists() and cur.is_symlink():
            raise ValueError(f"备份路径不允许包含符号链接: {cur}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_resolved) or resolved == base_resolved:
        raise ValueError(f"路径越界逃逸备份根目录: {rel_path!r}")
    return candidate


def _assert_local_docker_endpoints(cfg: dict[str, str]) -> None:
    """保证配置端点与本地 Docker 容器一致，防止备份/清理与恢复跨实例错位操作。"""
    pg_host = (cfg.get("POSTGRES_HOST") or "127.0.0.1").strip().lower()
    pg_port = str(cfg.get("POSTGRES_PORT") or "5432").strip()
    mongo_host = (cfg.get("MONGO_HOST") or "127.0.0.1").strip().lower()
    mongo_port = str(cfg.get("MONGO_PORT") or "27017").strip()
    if pg_host not in ("127.0.0.1", "localhost") or pg_port != "5432":
        raise ValueError(f"PostgreSQL 端点 ({pg_host}:{pg_port}) 与本地容器不一致，拒绝执行容器操作")
    if mongo_host not in ("127.0.0.1", "localhost") or mongo_port != "27017":
        raise ValueError(f"MongoDB 端点 ({mongo_host}:{mongo_port}) 与本地容器不一致，拒绝执行容器操作")


def _calculate_payload_hash(payload: Any) -> str:
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _make_s3_client(cfg: dict[str, str], role: str = "default"):
    access_key = cfg.get("S3_ACCESS_KEY_ID", "")
    secret_key = cfg.get("S3_SECRET_ACCESS_KEY", "")
    if role == "private":
        access_key = cfg.get("S3_PRIVATE_ACCESS_KEY_ID") or access_key
        secret_key = cfg.get("S3_PRIVATE_SECRET_ACCESS_KEY") or secret_key
    return boto3.client(
        "s3",
        endpoint_url=cfg.get("S3_ENDPOINT_URL", "http://127.0.0.1:9000"),
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=cfg.get("S3_REGION_NAME") or cfg.get("S3_REGION") or "us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def _pg_connect(cfg: dict[str, str], dbname: str):
    return psycopg.connect(
        host=cfg.get("POSTGRES_HOST", "127.0.0.1"),
        port=int(cfg.get("POSTGRES_PORT", "5432") or 5432),
        user=cfg.get("POSTGRES_USER", "postgres"),
        password=cfg.get("POSTGRES_PASSWORD", ""),
        dbname=dbname,
        autocommit=True,
    )


def _with_pg_admin_overrides(
    cfg: dict[str, str],
    *,
    pg_admin_user: str | None = None,
    pg_admin_password: str | None = None,
) -> dict[str, str]:
    """恢复演练需要 CREATE/DROP DATABASE 权限；允许显式传入或从环境变量读取管理员凭据，不改动原配置字典。"""
    merged = dict(cfg)
    admin_user = (pg_admin_user if pg_admin_user is not None else os.environ.get("BACKUP_PG_ADMIN_USER", "")).strip()
    admin_pass = pg_admin_password if pg_admin_password is not None else os.environ.get("BACKUP_PG_ADMIN_PASSWORD")
    if admin_user:
        merged["POSTGRES_USER"] = admin_user
    if admin_pass is not None and admin_pass != "":
        merged["POSTGRES_PASSWORD"] = admin_pass
    return merged


def build_pg_dump_command(
    cfg: dict[str, str],
    *,
    source_pg: str,
    backend: str = "auto",
) -> tuple[list[str], dict[str, str]]:
    """构建 pg_dump 命令与子进程环境变量（native 模式通过 PGPASSWORD 环境变量传密，避免暴露命令行）。"""
    if not _SAFE_DB_IDENT_RE.fullmatch(source_pg or ""):
        raise ValueError(f"非法的 PostgreSQL 库名: {source_pg!r}")
    mode = resolve_backend(backend)
    env = os.environ.copy()
    if mode == "native":
        env["PGPASSWORD"] = cfg.get("POSTGRES_PASSWORD", "")
        cmd = [
            _find_native_binary("pg_dump") or "pg_dump",
            "-h", cfg.get("POSTGRES_HOST", "127.0.0.1"),
            "-p", str(cfg.get("POSTGRES_PORT", "5432") or "5432"),
            "-U", cfg.get("POSTGRES_USER", "postgres"),
            "-Fc",
            "--no-owner",
            "--no-privileges",
            source_pg,
        ]
        return cmd, env
    _assert_local_docker_endpoints(cfg)
    cmd = [
        "docker", "exec", "-i",
        "-e", f"PGPASSWORD={cfg.get('POSTGRES_PASSWORD', '')}",
        POSTGRES_CONTAINER,
        "pg_dump",
        "-h", "127.0.0.1",
        "-p", "5432",
        "-U", cfg.get("POSTGRES_USER", "postgres"),
        "-Fc",
        "--no-owner",
        "--no-privileges",
        source_pg,
    ]
    return cmd, env


def build_pg_restore_command(
    cfg: dict[str, str],
    *,
    target_pg: str,
    backend: str = "auto",
) -> tuple[list[str], dict[str, str]]:
    """构建 pg_restore 命令与子进程环境变量。"""
    if not _SAFE_DB_IDENT_RE.fullmatch(target_pg or ""):
        raise ValueError(f"非法的 PostgreSQL 目标库名: {target_pg!r}")
    mode = resolve_backend(backend)
    env = os.environ.copy()
    if mode == "native":
        env["PGPASSWORD"] = cfg.get("POSTGRES_PASSWORD", "")
        cmd = [
            _find_native_binary("pg_restore") or "pg_restore",
            "-h", cfg.get("POSTGRES_HOST", "127.0.0.1"),
            "-p", str(cfg.get("POSTGRES_PORT", "5432") or "5432"),
            "-U", cfg.get("POSTGRES_USER", "postgres"),
            "--no-owner",
            "--no-privileges",
            f"--dbname={target_pg}",
        ]
        return cmd, env
    _assert_local_docker_endpoints(cfg)
    cmd = [
        "docker", "exec", "-i",
        "-e", f"PGPASSWORD={cfg.get('POSTGRES_PASSWORD', '')}",
        POSTGRES_CONTAINER,
        "pg_restore",
        "-h", "127.0.0.1",
        "-p", "5432",
        "-U", cfg.get("POSTGRES_USER", "postgres"),
        "--no-owner",
        "--no-privileges",
        f"--dbname={target_pg}",
    ]
    return cmd, env


def build_mongodump_command(
    cfg: dict[str, str],
    *,
    source_mongo: str,
    backend: str = "auto",
) -> list[str]:
    """构建 mongodump 命令。"""
    if not _SAFE_DB_IDENT_RE.fullmatch(source_mongo or ""):
        raise ValueError(f"非法的 MongoDB 库名: {source_mongo!r}")
    mode = resolve_backend(backend)
    if mode == "native":
        return [
            _find_native_binary("mongodump") or "mongodump",
            "--host", cfg.get("MONGO_HOST", "127.0.0.1"),
            "--port", str(cfg.get("MONGO_PORT", "27017") or "27017"),
            "--username", cfg.get("MONGO_USER", "root"),
            "--password", cfg.get("MONGO_PASSWORD", ""),
            "--authenticationDatabase", cfg.get("MONGO_AUTH_SOURCE", "admin"),
            "--db", source_mongo,
            "--archive",
            "--gzip",
        ]
    _assert_local_docker_endpoints(cfg)
    return [
        "docker", "exec", "-i",
        MONGO_CONTAINER,
        "mongodump",
        "--host", "127.0.0.1",
        "--port", "27017",
        "--username", cfg.get("MONGO_USER", "root"),
        "--password", cfg.get("MONGO_PASSWORD", ""),
        "--authenticationDatabase", cfg.get("MONGO_AUTH_SOURCE", "admin"),
        "--db", source_mongo,
        "--archive",
        "--gzip",
    ]


def _mongo_client(cfg: dict[str, str]) -> MongoClient:
    return MongoClient(
        host=cfg.get("MONGO_HOST", "127.0.0.1"),
        port=int(cfg.get("MONGO_PORT", "27017") or 27017),
        username=cfg.get("MONGO_USER", "root"),
        password=cfg.get("MONGO_PASSWORD", ""),
        authSource=cfg.get("MONGO_AUTH_SOURCE", "admin"),
        serverSelectionTimeoutMS=5000,
    )


def _read_pg_storage_keys(cur) -> list[str]:
    keys = []
    existing_tables = {}
    for table, column in _STORAGE_KEY_COLUMNS:
        if table not in existing_tables:
            cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
            existing_tables[table] = bool(cur.fetchone()[0])
        if existing_tables[table]:
            cur.execute(sql.SQL("SELECT {column} FROM {table} WHERE {column} <> ''").format(
                column=sql.Identifier(column), table=sql.Identifier("public", table),
            ))
            keys.extend(str(row[0]) for row in cur.fetchall())
    return keys


def _require_private_bucket(keys: list[str], private_bucket: str, default_bucket: str) -> None:
    if (not private_bucket or private_bucket == default_bucket) and any(_s3_role(key) == "private" for key in keys):
        raise ValueError("PostgreSQL 快照引用了 p/o/ 或 p/r/ 私有对象，必须配置独立的 S3_PRIVATE_BUCKET")


def _read_s3_object(s3, bucket: str, key: str) -> tuple[bytes, str]:
    resp = s3.get_object(Bucket=bucket, Key=key)
    with closing(resp["Body"]) as stream:
        body = stream.read()
    return body, str(resp.get("ContentType") or "")


def _backup_s3_bucket(s3, bucket: str, role: str, s3_dir: Path) -> dict[str, Any]:
    s3_dir.mkdir(mode=0o700, parents=True)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []) or []:
            key = str(obj["Key"])
            if not _s3_key_allowed_in_bucket(key, role):
                raise ValueError(f"S3 对象键位于错误的桶角色 {role}: {key}")
            rel = _safe_s3_rel_path(key)
            if key in seen:
                raise ValueError(f"S3 对象键重复: {role}/{key}")
            seen.add(key)
            local_obj = _resolve_under_base(s3_dir, rel)
            local_obj.parent.mkdir(parents=True, exist_ok=True)
            body, content_type = _read_s3_object(s3, bucket, key)
            if len(body) != obj["Size"]:
                raise ValueError(f"S3 对象大小与清单不符: {role}/{key}")
            local_obj.write_bytes(body)
            items.append({
                "key": key,
                "rel_path": PurePosixPath(*rel.parts).as_posix(),
                "size": len(body),
                "content_type": content_type,
                "sha256": hashlib.sha256(body).hexdigest(),
            })
    return {"bucket": bucket, "object_count": len(items), "total_bytes": sum(it["size"] for it in items), "objects": items}


def _publish_backup_manifest(backup_dir: Path, manifest: dict[str, Any]) -> None:
    # 轮转只识别最终文件名；避免中途中断时把写了一半的清单当作成功。
    pending = backup_dir / f".{_BACKUP_MANIFEST}.tmp"
    with pending.open("x", encoding="utf-8") as fp:
        json.dump(manifest, fp, ensure_ascii=False, indent=2)
    pending.replace(backup_dir / _BACKUP_MANIFEST)


def run_backup(
    *,
    env_file: Path | str,
    backup_dir: Path,
    backend: str = "auto",
    publish_manifest: bool = True,
) -> dict[str, Any]:
    """只读备份 PostgreSQL（custom dump）、MongoDB（gzip archive）与 RustFS 全量对象到 backup_dir。"""
    cfg = load_env_config(env_file)
    resolved_backend = resolve_backend(backend)
    if resolved_backend == "docker":
        _assert_local_docker_endpoints(cfg)
    src_pg = cfg["POSTGRES_DB"]
    src_mongo = cfg["MONGO_NAME"]
    src_bucket = cfg["S3_BUCKET"]
    src_private_bucket = cfg.get("S3_PRIVATE_BUCKET", "").strip()

    backup_dir = Path(backup_dir)
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if backup_dir.is_symlink() or any(backup_dir.iterdir()):
        raise ValueError("备份目录必须为空且不能是符号链接，拒绝覆盖已有备份")

    # 1. 让引用对账与 pg_dump 使用同一个 MVCC 快照，避免并发上传漏检。
    pg_dump_path = backup_dir / "postgres.dump"
    pg_cmd, pg_env = build_pg_dump_command(cfg, source_pg=src_pg, backend=resolved_backend)
    with _pg_connect(cfg, src_pg) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute("SELECT pg_export_snapshot()")
        snapshot_id = cur.fetchone()[0]
        storage_keys = _read_pg_storage_keys(cur)
        _require_private_bucket(storage_keys, src_private_bucket, src_bucket)
        _assert_source_buckets(src_bucket, src_private_bucket)
        pg_cmd.insert(-1, f"--snapshot={snapshot_id}")
        with pg_dump_path.open("xb") as fp:
            pg_proc = subprocess.run(pg_cmd, env=pg_env, stdout=fp, stderr=subprocess.PIPE, check=False)
        if pg_proc.returncode != 0:
            raise RuntimeError(f"pg_dump failed: {pg_proc.stderr.decode('utf-8', 'replace')}")

    # 2. MongoDB mongodump (--archive --gzip) 流式输出到本地
    mongo_dump_path = backup_dir / "mongo.archive.gz"
    mongo_cmd = build_mongodump_command(cfg, source_mongo=src_mongo, backend=resolved_backend)
    with mongo_dump_path.open("wb") as fp:
        m_proc = subprocess.run(mongo_cmd, stdout=fp, stderr=subprocess.PIPE, check=False)
    if m_proc.returncode != 0:
        raise RuntimeError(f"mongodump failed: {m_proc.stderr.decode('utf-8', 'replace')}")

    # 3. 分桶下载，不允许用另一个桶中恰好同名的对象满足 SQL 引用。
    buckets = {}
    for role, name in (("default", src_bucket), ("private", src_private_bucket)):
        if name:
            buckets[role] = _backup_s3_bucket(_make_s3_client(cfg, role), name, role, backup_dir / "rustfs" / role)
    keys_by_role = {role: {item["key"] for item in bucket["objects"]} for role, bucket in buckets.items()}
    missing_keys = sorted({key for key in storage_keys if key not in keys_by_role.get(_s3_role(key), ())})
    if missing_keys:
        raise ValueError(f"S3 备份缺少 {len(missing_keys)} 个 PostgreSQL 引用对象: {missing_keys[:10]}")

    s3_manifest_path = backup_dir / "s3_manifest.json"
    s3_manifest_path.write_text(json.dumps({"version": _BACKUP_VERSION, "buckets": buckets},
                                           ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = {
        "version": _BACKUP_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "backend": resolved_backend,
        "source": {
            "postgres_db": src_pg,
            "mongo_db": src_mongo,
            "s3_bucket": src_bucket,
            "s3_private_bucket": src_private_bucket,
        },
        "artifacts": {
            "postgres_dump": {
                "file": "postgres.dump",
                "size": pg_dump_path.stat().st_size,
                "sha256": _sha256_file(pg_dump_path),
            },
            "mongo_archive": {
                "file": "mongo.archive.gz",
                "size": mongo_dump_path.stat().st_size,
                "sha256": _sha256_file(mongo_dump_path),
            },
            "s3_manifest": {
                "file": "s3_manifest.json",
                "sha256": _sha256_file(s3_manifest_path),
                "object_count": sum(bucket["object_count"] for bucket in buckets.values()),
                "total_bytes": sum(bucket["total_bytes"] for bucket in buckets.values()),
            },
        },
    }
    _verify_backup_artifacts(backup_dir, manifest=manifest)
    if publish_manifest:
        _publish_backup_manifest(backup_dir, manifest)
    return manifest


def _s3_backup_root(backup_dir: Path, version: int, role: str) -> Path:
    return backup_dir / "s3_objects" if version == 1 else backup_dir / "rustfs" / role


def _verify_backup_artifacts(
    backup_dir: Path, *, manifest: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if manifest is None:
        manifest = json.loads((backup_dir / _BACKUP_MANIFEST).read_text(encoding="utf-8"))
    version = manifest.get("version", 1)
    if version not in (1, _BACKUP_VERSION):
        raise ValueError(f"不支持的备份清单版本: {version!r}")

    artifacts = [("postgres_dump", "postgres.dump"), ("mongo_archive", "mongo.archive.gz")]
    if version == _BACKUP_VERSION:
        artifacts.append(("s3_manifest", "s3_manifest.json"))
    for name, filename in artifacts:
        meta = manifest["artifacts"][name]
        path = _resolve_under_base(backup_dir, filename)
        if meta["file"] != filename or not path.is_file() or _sha256_file(path) != meta["sha256"]:
            raise ValueError(f"{filename} SHA-256 校验失败")

    raw_s3 = json.loads(_resolve_under_base(backup_dir, "s3_manifest.json").read_text(encoding="utf-8"))
    if raw_s3.get("version", 1) != version:
        raise ValueError("备份与 S3 清单版本不一致")
    if version == 1:
        buckets = {"default": raw_s3}
    else:
        buckets = raw_s3["buckets"]
        source = manifest["source"]
        expected_buckets = {"default": source["s3_bucket"]}
        if source["s3_private_bucket"]:
            expected_buckets["private"] = source["s3_private_bucket"]
        if {role: bucket["bucket"] for role, bucket in buckets.items()} != expected_buckets:
            raise ValueError("S3 桶清单缺失或与备份记录不一致")

    for role, bucket in buckets.items():
        items = bucket["objects"]
        seen: set[str] = set()
        if bucket["object_count"] != len(items) or bucket["total_bytes"] != sum(it["size"] for it in items):
            raise ValueError(f"S3 对象清单数量或大小不符: {role}")
        for item in items:
            key = item["key"]
            rel = _safe_s3_rel_path(key).as_posix()
            if not _s3_key_allowed_in_bucket(key, role) or key in seen or rel != item["rel_path"]:
                raise ValueError(f"S3 对象清单中有错误的桶角色、重复键或路径: {role}/{key}")
            seen.add(key)
            obj_root = _s3_backup_root(backup_dir, version, role).relative_to(backup_dir)
            obj_path = _resolve_under_base(backup_dir, obj_root / rel)
            if (not obj_path.is_file() or obj_path.stat().st_size != item["size"]
                    or _sha256_file(obj_path) != item["sha256"]):
                raise ValueError(f"S3 backup object checksum mismatch: {role}/{key}")

    return manifest, {"version": version, "buckets": buckets}


def _snapshot_pg_summary(cfg: dict[str, str], dbname: str) -> dict[str, Any]:
    with _pg_connect(cfg, dbname) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM wagtailcore_page")
            total_pages = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE p.live) FROM blog_blogpage b JOIN wagtailcore_page p ON p.id = b.page_ptr_id")
            row = cur.fetchone()
            blog_total, blog_live = int(row[0]), int(row[1])
            cur.execute("SELECT COUNT(*) FROM media_library_customimage")
            images = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM media_library_customdocument")
            docs = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM comments_comment")
            comments = int(cur.fetchone()[0])
            cur.execute("SELECT COALESCE(SUM(total_pv), 0) FROM analytics_pageanalyticstotal")
            pv_sum = int(cur.fetchone()[0])
            cur.execute(
                "SELECT p.id, r.content FROM blog_blogpage b "
                "JOIN wagtailcore_page p ON p.id = b.page_ptr_id "
                "JOIN wagtailcore_revision r ON r.id = p.live_revision_id "
                "WHERE p.live = TRUE AND p.live_revision_id IS NOT NULL"
            )
            pointers: list[dict[str, Any]] = []
            for pid, raw_content in cur.fetchall():
                cdict = raw_content if isinstance(raw_content, dict) else json.loads(raw_content)
                for ptr in cdict.get("_external_field_pointers", []) or []:
                    pointers.append({"page_id": int(pid), **ptr})
            storage_keys = _read_pg_storage_keys(cur)
    return {
        "total_pages": total_pages,
        "blog_total": blog_total,
        "blog_live": blog_live,
        "images": images,
        "documents": docs,
        "comments": comments,
        "pv_sum": pv_sum,
        "pointers": pointers,
        "storage_keys": storage_keys,
    }


def _cleanup_s3_bucket(s3, bucket: str) -> None:
    try:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            objs = [{"Key": o["Key"]} for o in (page.get("Contents") or [])]
            if objs:
                result = s3.delete_objects(Bucket=bucket, Delete={"Objects": objs})
                if result.get("Errors"):
                    raise RuntimeError(f"演练桶 {bucket} 有对象删除失败: {result['Errors']}")
        s3.delete_bucket(Bucket=bucket)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchBucket":
            raise


def _cleanup_drill_targets(
    cfg: dict[str, str],
    *,
    source_pg: str,
    source_mongo: str,
    source_bucket: str,
    target_pg: str,
    target_mongo: str,
    target_bucket: str,
    source_private_bucket: str = "",
    target_private_bucket: str | None = None,
    backend: str = "docker",
) -> None:
    assert_safe_drill_targets(
        source_pg=source_pg,
        source_mongo=source_mongo,
        source_bucket=source_bucket,
        target_pg=target_pg,
        target_mongo=target_mongo,
        target_bucket=target_bucket,
        source_private_bucket=source_private_bucket or cfg.get("S3_PRIVATE_BUCKET", "").strip(),
        target_private_bucket=target_private_bucket,
    )
    if backend == "docker":
        _assert_local_docker_endpoints(cfg)
    # 一端失败也要尝试清理其他端；非“桶不存在”的错误不能伪报清理成功。
    errors = []
    try:
        with _pg_connect(cfg, "postgres") as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (target_pg,),
            )
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(target_pg)))
    except Exception as exc:
        errors.append(exc)
    try:
        with closing(_mongo_client(cfg)) as mc:
            mc.drop_database(target_mongo)
    except Exception as exc:
        errors.append(exc)
    for role, bucket in (("default", target_bucket), ("private", target_private_bucket)):
        if bucket:
            try:
                _cleanup_s3_bucket(_make_s3_client(cfg, role), bucket)
            except Exception as exc:
                errors.append(exc)
    if errors:
        raise ExceptionGroup("演练目标清理失败", errors)


def build_mongorestore_command(
    cfg: dict[str, str],
    *,
    source_mongo: str,
    target_mongo: str,
    backend: str = "auto",
) -> list[str]:
    """构建带严格 --nsInclude / --nsFrom / --nsTo 范围约束的 mongorestore 命令，绝不放行其他库集合。"""
    if not _SAFE_DB_IDENT_RE.fullmatch(source_mongo or "") or not _SAFE_DB_IDENT_RE.fullmatch(target_mongo or ""):
        raise ValueError(f"非法的 MongoDB 库名: source={source_mongo!r}, target={target_mongo!r}")
    mode = resolve_backend(backend)
    common_tail = [
        "--username", cfg.get("MONGO_USER", "root"),
        "--password", cfg.get("MONGO_PASSWORD", ""),
        "--authenticationDatabase", cfg.get("MONGO_AUTH_SOURCE", "admin"),
        "--archive",
        "--gzip",
        "--drop",
        f"--nsInclude={source_mongo}.*",
        f"--nsFrom={source_mongo}.*",
        f"--nsTo={target_mongo}.*",
    ]
    if mode == "native":
        return [
            _find_native_binary("mongorestore") or "mongorestore",
            "--host", cfg.get("MONGO_HOST", "127.0.0.1"),
            "--port", str(cfg.get("MONGO_PORT", "27017") or "27017"),
            *common_tail,
        ]
    _assert_local_docker_endpoints(cfg)
    return [
        "docker", "exec", "-i",
        MONGO_CONTAINER,
        "mongorestore",
        "--host", "127.0.0.1",
        "--port", "27017",
        *common_tail,
    ]


def prune_old_backups(
    backup_root: Path,
    *,
    keep_last: int,
    prefix: str = "",
) -> list[str]:
    """
    仅清理 backup_root 下带 backup_manifest.json 且匹配前缀的旧备份子目录，保留最新 keep_last 份。
    拒绝符号链接与无清单目录，防止误删非备份文件。
    """
    if keep_last <= 0:
        return []
    root = Path(backup_root)
    if not root.is_dir() or root.is_symlink():
        return []
    candidates: list[Path] = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if prefix and not child.name.startswith(prefix):
            continue
        if not (child / _BACKUP_MANIFEST).is_file():
            continue
        candidates.append(child)
    candidates.sort(key=lambda p: p.name, reverse=True)
    removed: list[str] = []
    for stale in candidates[keep_last:]:
        shutil.rmtree(stale)
        removed.append(stale.name)
    return removed


def _require_private_drill_policy(s3, bucket: str) -> None:
    # 新建桶使用默认私有 ACL；只接受明确的“未配置策略”，不把权限错误当作安全。
    try:
        s3.get_bucket_policy(Bucket=bucket)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchBucketPolicy":
            return
        raise
    raise ValueError(f"私有演练桶 {bucket} 存在 bucket policy，拒绝写入")


def _verify_restored_bucket(s3, bucket: str, items: list[dict[str, Any]], keys: list[str]) -> dict[str, Any]:
    expected = {item["key"]: item["sha256"] for item in items}
    restored: set[str] = set()
    hash_mismatches = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []) or []:
            key = obj["Key"]
            restored.add(key)
            if key in expected:
                body, _ = _read_s3_object(s3, bucket, key)
                if hashlib.sha256(body).hexdigest() != expected[key]:
                    hash_mismatches.append(key)
    return {
        "expected_manifest_objects": len(expected),
        "restored_bucket_objects": len(restored),
        "referenced_storage_keys": len(keys),
        "missing_referenced_keys": sorted(set(keys) - restored),
        "missing_manifest_keys": sorted(expected.keys() - restored),
        "extra_keys": sorted(restored - expected.keys()),
        "hash_mismatch_keys": sorted(hash_mismatches),
    }


def run_restore_drill(
    *,
    env_file: Path | str,
    backup_dir: Path,
    target_pg: str = "myblog_drill_tmp",
    target_mongo: str = "myblog_drill_tmp",
    target_bucket: str = "myblog-drill-tmp",
    target_private_bucket: str = _DEFAULT_PRIVATE_DRILL_BUCKET,
    cleanup_after: bool = True,
    backend: str = "auto",
    pg_admin_user: str | None = None,
    pg_admin_password: str | None = None,
    pending_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将 backup_dir 还原到完全隔离的临时库/桶并执行三端交叉核验。"""
    cfg = load_env_config(env_file)
    resolved_backend = resolve_backend(backend)
    if resolved_backend == "docker":
        _assert_local_docker_endpoints(cfg)
    pg_admin_cfg = _with_pg_admin_overrides(
        cfg,
        pg_admin_user=pg_admin_user,
        pg_admin_password=pg_admin_password,
    )
    backup_dir = Path(backup_dir)
    manifest, s3_manifest = _verify_backup_artifacts(backup_dir, manifest=pending_manifest)
    src_pg = manifest["source"]["postgres_db"]
    src_mongo = manifest["source"]["mongo_db"]
    src_bucket = manifest["source"]["s3_bucket"]
    src_private_bucket = cfg.get("S3_PRIVATE_BUCKET", "").strip()
    source_buckets = s3_manifest["buckets"]
    backup_private_bucket = source_buckets.get("private", {}).get("bucket", "")
    if (
        src_pg != cfg.get("POSTGRES_DB")
        or src_mongo != cfg.get("MONGO_NAME")
        or src_bucket != cfg.get("S3_BUCKET")
        or src_bucket != source_buckets["default"]["bucket"]
        or (backup_private_bucket and backup_private_bucket != src_private_bucket)
    ):
        raise ValueError(
            "备份的源库或桶名与配置不一致，拒绝执行恢复或清理"
        )

    if not target_private_bucket:
        raise ValueError("私有演练桶名不能为空")
    targets = dict(
        source_pg=src_pg,
        source_mongo=src_mongo,
        source_bucket=src_bucket,
        target_pg=target_pg,
        target_mongo=target_mongo,
        target_bucket=target_bucket,
        source_private_bucket=src_private_bucket,
        target_private_bucket=target_private_bucket,
    )
    assert_safe_drill_targets(**targets)
    if "private" not in source_buckets:
        targets["target_private_bucket"] = None
    target_buckets = {"default": target_bucket}
    if targets["target_private_bucket"] is not None:
        target_buckets["private"] = target_private_bucket

    # 预清理并建出干净隔离演练库/桶
    _cleanup_drill_targets(pg_admin_cfg, **targets, backend=resolved_backend)
    passed = False
    try:
        with _pg_connect(pg_admin_cfg, "postgres") as conn:
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} WITH ENCODING 'UTF8'").format(sql.Identifier(target_pg))
                )

        # 1. PostgreSQL pg_restore
        pg_dump_path = backup_dir / "postgres.dump"
        pg_restore_cmd, pg_restore_env = build_pg_restore_command(
            pg_admin_cfg,
            target_pg=target_pg,
            backend=resolved_backend,
        )
        with pg_dump_path.open("rb") as fp:
            pr = subprocess.run(pg_restore_cmd, env=pg_restore_env, stdin=fp, stderr=subprocess.PIPE, check=False)
        if pr.returncode != 0:
            raise RuntimeError(f"pg_restore failed: {pr.stderr.decode('utf-8', 'replace')}")
        dst_pg_sum = _snapshot_pg_summary(pg_admin_cfg, target_pg)
        _require_private_bucket(dst_pg_sum["storage_keys"], backup_private_bucket, src_bucket)

        # 2. MongoDB mongorestore (--nsInclude + --nsFrom -> --nsTo)
        mongo_dump_path = backup_dir / "mongo.archive.gz"
        mongo_restore_cmd = build_mongorestore_command(
            cfg,
            source_mongo=src_mongo,
            target_mongo=target_mongo,
            backend=resolved_backend,
        )
        with mongo_dump_path.open("rb") as fp:
            mr = subprocess.run(mongo_restore_cmd, stdin=fp, stderr=subprocess.PIPE, check=False)
        if mr.returncode != 0:
            raise RuntimeError(f"mongorestore failed: {mr.stderr.decode('utf-8', 'replace')}")

        # 3. RustFS 恢复至隔离桶
        clients = {role: _make_s3_client(cfg, role) for role in target_buckets}
        for role, bucket in target_buckets.items():
            clients[role].create_bucket(Bucket=bucket)
            if role == "private":
                _require_private_drill_policy(clients[role], bucket)
        for role, bucket in target_buckets.items():
            obj_root = _s3_backup_root(backup_dir, s3_manifest["version"], role).relative_to(backup_dir)
            for item in source_buckets[role]["objects"]:
                obj_path = _resolve_under_base(backup_dir, obj_root / item["rel_path"])
                kwargs = {"Bucket": bucket, "Key": item["key"], "Body": obj_path.read_bytes()}
                if item.get("content_type"):
                    kwargs["ContentType"] = item["content_type"]
                clients[role].put_object(**kwargs)

        # 4. 跨存储交叉核验：对比源库与恢复演练库、核验 Mongo 指针哈希、核验 S3 物理对象
        src_pg_sum = _snapshot_pg_summary(cfg, src_pg)

        count_keys = ("total_pages", "blog_total", "blog_live", "images", "documents", "comments", "pv_sum")
        pg_mismatches = {
            k: {"source": src_pg_sum[k], "restored": dst_pg_sum[k]}
            for k in count_keys
            if src_pg_sum[k] != dst_pg_sum[k]
        }

        mc = _mongo_client(cfg)
        try:
            src_mongo_count = mc[src_mongo]["content_field_versions"].count_documents({})
            dst_col = mc[target_mongo]["content_field_versions"]
            dst_mongo_count = dst_col.count_documents({})
            mongo_missing = 0
            mongo_hash_mismatch = 0
            for ptr in dst_pg_sum["pointers"]:
                doc = dst_col.find_one({
                    "document_uuid": str(ptr["document_uuid"]),
                    "field_name": ptr["field_name"],
                    "version_id": ptr["version_id"],
                })
                if doc is None:
                    mongo_missing += 1
                    continue
                actual_hash = _calculate_payload_hash(doc.get("payload"))
                if actual_hash != doc.get("content_hash") or (ptr.get("content_hash") and actual_hash != ptr["content_hash"]):
                    mongo_hash_mismatch += 1
            # 同步校验恢复库内所有草稿与历史字段版本的载荷哈希完整性
            all_docs_hash_mismatch = 0
            for doc in dst_col.find({}, {"payload": 1, "content_hash": 1}):
                if _calculate_payload_hash(doc.get("payload")) != doc.get("content_hash"):
                    all_docs_hash_mismatch += 1
        finally:
            mc.close()

        by_role = {
            role: _verify_restored_bucket(
                clients[role], bucket, source_buckets[role]["objects"],
                [key for key in dst_pg_sum["storage_keys"] if _s3_role(key) == role],
            )
            for role, bucket in target_buckets.items()
        }
        s3_counts = ("expected_manifest_objects", "restored_bucket_objects", "referenced_storage_keys")
        s3_errors = ("missing_referenced_keys", "missing_manifest_keys", "extra_keys", "hash_mismatch_keys")
        rustfs = {name: sum(stats[name] for stats in by_role.values()) for name in s3_counts}
        rustfs.update({name: sorted(key for stats in by_role.values() for key in stats[name]) for name in s3_errors})
        rustfs["by_role"] = by_role

        passed = (
            not pg_mismatches
            and src_mongo_count == dst_mongo_count
            and mongo_missing == 0
            and mongo_hash_mismatch == 0
            and all_docs_hash_mismatch == 0
            and not any(rustfs[name] for name in s3_errors)
        )
        return {
            "passed": passed,
            "backend": resolved_backend,
            "source": {"postgres": src_pg, "mongo": src_mongo, "s3_bucket": src_bucket,
                       "s3_private_bucket": backup_private_bucket or None},
            "restored": {"postgres": target_pg, "mongo": target_mongo, "s3_bucket": target_bucket,
                         "s3_private_bucket": target_buckets.get("private")},
            "pg_counts": {k: dst_pg_sum[k] for k in count_keys},
            "pg_mismatches": pg_mismatches,
            "mongo": {
                "source_docs": src_mongo_count,
                "restored_docs": dst_mongo_count,
                "checked_live_pointers": len(dst_pg_sum["pointers"]),
                "missing_pointers": mongo_missing,
                "hash_mismatches": mongo_hash_mismatch,
                "all_docs_hash_mismatches": all_docs_hash_mismatch,
            },
            "rustfs": rustfs,
            "cleaned_up": cleanup_after or not passed,
        }
    finally:
        if cleanup_after or not passed:
            _cleanup_drill_targets(pg_admin_cfg, **targets, backend=resolved_backend)


def main() -> int:
    parser = argparse.ArgumentParser(description="myblog 三端联合备份与隔离恢复演练工具")
    parser.add_argument("--env-file", default=".env.staging", help="源环境配置（默认 .env.staging）")
    parser.add_argument(
        "--backend",
        choices=("auto", "native", "docker"),
        default="auto",
        help="执行模式：auto 自动探测本机原生命令或旧 Docker 容器（默认 auto）",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="显式指定单次备份输出/读取目录",
    )
    parser.add_argument(
        "--backup-root",
        default=None,
        help="定时备份根目录（配合自动时间戳子目录与 --keep-last 轮转清理）",
    )
    parser.add_argument(
        "--backup-prefix",
        default="backup_",
        help="配合 --backup-root 使用的子目录前缀（默认 backup_）",
    )
    parser.add_argument(
        "--keep-last",
        type=int,
        default=0,
        help="备份成功后在 --backup-root 下仅保留最新 N 份带清单的备份（默认 0 不清理）",
    )
    parser.add_argument("--backup", action="store_true", help="执行只读三端备份")
    parser.add_argument("--drill-restore", action="store_true", help="执行隔离恢复与交叉对账演练")
    parser.add_argument("--target-pg-db", default="myblog_drill_tmp")
    parser.add_argument("--target-mongo-db", default="myblog_drill_tmp")
    parser.add_argument("--target-s3-bucket", default="myblog-drill-tmp")
    parser.add_argument("--drill-s3-private-bucket", default=_DEFAULT_PRIVATE_DRILL_BUCKET,
                        help="私有媒体演练桶（默认 myblog-private-drill-tmp）")
    parser.add_argument("--pg-admin-user", default=None, help="恢复演练建/删库用 PG 管理员账号（默认沿用 env 或 BACKUP_PG_ADMIN_USER）")
    parser.add_argument("--pg-admin-password", default=None, help="恢复演练建/删库用 PG 管理员密码")
    parser.add_argument("--keep-drill-targets", action="store_true", help="演练后保留临时隔离库/桶")
    args = parser.parse_args()

    if not (args.backup or args.drill_restore):
        parser.error("请至少指定 --backup 或 --drill-restore 之一。")

    if args.backup_dir:
        bdir = Path(args.backup_dir)
    elif args.backup_root:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        bdir = Path(args.backup_root) / f"{args.backup_prefix}{ts}"
    else:
        bdir = ROOT_DIR / "output" / "backups" / datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    out: dict[str, Any] = {}
    if args.backup:
        out["backup"] = run_backup(env_file=args.env_file, backup_dir=bdir, backend=args.backend,
                                   publish_manifest=not args.drill_restore)
        out["backup_dir"] = str(bdir)
    if args.drill_restore:
        out["restore_drill"] = run_restore_drill(
            env_file=args.env_file,
            backup_dir=bdir,
            target_pg=args.target_pg_db,
            target_mongo=args.target_mongo_db,
            target_bucket=args.target_s3_bucket,
            target_private_bucket=args.drill_s3_private_bucket,
            cleanup_after=not args.keep_drill_targets,
            backend=args.backend,
            pg_admin_user=args.pg_admin_user,
            pg_admin_password=args.pg_admin_password,
            pending_manifest=out.get("backup"),
        )
        if args.backup and out["restore_drill"]["passed"]:
            _publish_backup_manifest(bdir, out["backup"])
    passed = not args.drill_restore or out["restore_drill"]["passed"]
    if args.backup and passed and args.keep_last > 0 and args.backup_root:
        out["pruned_backups"] = prune_old_backups(
            Path(args.backup_root), keep_last=args.keep_last, prefix=args.backup_prefix,
        )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not passed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
