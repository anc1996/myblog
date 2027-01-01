"""只读比较 myblog 的 PostgreSQL 迁移记录和 public 索引。"""

import argparse
import logging
import os
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
import sys

from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parents[1]
TEST_ENV = ROOT / ".env.test"
PRODUCTION_ENV = Path("/etc/myblog/.env.production")
DATABASE_NAMES = ("myblog_dev", "test_myblog", "myblog_prod")
REQUIRED_INDEX = ("discovery_publishedsearchchunk", "disc_chunk_norm_trgm_gin")
REQUIRED_INDEX_DEFINITION = (
    "CREATE INDEX disc_chunk_norm_trgm_gin ON public.discovery_publishedsearchchunk "
    "USING gin (normalized_text gin_trgm_ops)"
)
CAST_EXCEPTIONS = {
    ("wagtailcore_workflowstate", "unique_in_progress_workflow"): (
        "base_content_type_id, object_id", ("in_progress", "needs_changes"),
    ),
    ("identity_avatarpurgetask", "uniq_active_avatar_purge_task"): (
        "storage_namespace, storage_key", ("pending", "processing", "blocked", "failed"),
    ),
}
INDEX_SQL = """
    SELECT tbl.relname, idx.relname, pg_catalog.pg_get_indexdef(idx.oid),
           i.indisvalid AND i.indisready AND i.indislive
    FROM pg_catalog.pg_index AS i
    JOIN pg_catalog.pg_class AS tbl ON tbl.oid = i.indrelid
    JOIN pg_catalog.pg_class AS idx ON idx.oid = i.indexrelid
    JOIN pg_catalog.pg_namespace AS ns ON ns.oid = tbl.relnamespace
                                      AND ns.oid = idx.relnamespace
    WHERE ns.nspname = 'public'
"""


@dataclass(frozen=True)
class Index:
    definition: str
    valid: bool


@dataclass(frozen=True)
class Snapshot:
    history: frozenset[tuple[str, str]]
    indexes: dict[tuple[str, str], Index]
    migration_count: int


def database_settings(include_production):
    dev, test, prod = DATABASE_NAMES

    def read_env(path, names):
        with path.open(encoding="utf-8") as stream:
            values = dotenv_values(stream=stream, interpolate=False)
        if any(values.get(key) != expected for key, expected in names.items()):
            raise ValueError("Unexpected database name")
        return values

    def connection_settings(name, values):
        host, port, user, password = (
            values.get(f"POSTGRES_{key}") for key in ("HOST", "PORT", "USER", "PASSWORD")
        )
        if not all((host, port, user, password)) or "," in host or not 1 <= int(port) <= 65535:
            raise ValueError("Incomplete PostgreSQL connection settings")
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": name,
            "HOST": host,
            "PORT": int(port),
            "USER": user,
            "PASSWORD": password,
            "OPTIONS": {
                "connect_timeout": 5,
                "options": (
                    "-c default_transaction_read_only=on -c search_path=public "
                    "-c lock_timeout=2000 -c statement_timeout=10000 "
                    "-c idle_in_transaction_session_timeout=10000 -c transaction_timeout=30000"
                ),
            },
        }

    local = read_env(TEST_ENV, {"POSTGRES_DB": dev, "POSTGRES_TEST_DB": test})
    targets = {name: connection_settings(name, local) for name in (dev, test)}
    if include_production:
        targets[prod] = connection_settings(prod, read_env(PRODUCTION_ENV, {"POSTGRES_DB": prod}))
    return targets


def setup_django(targets):
    import django
    from django.conf import settings

    sys.path.insert(0, str(ROOT))
    os.environ["DJANGO_SETTINGS_MODULE"] = "myblog.settings.dev"
    os.environ["MYBLOG_ENV_FILE"] = str(TEST_ENV)
    # 普通 ORM 调用不能误连数据库；审计只能使用上面校验过的专用别名。
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.dummy"}, **targets}
    settings.DEBUG = False
    settings.LOGGING_CONFIG = None
    django.setup()


def inspect_migrations(connection):
    from django.db.migrations.exceptions import InconsistentMigrationHistory
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    loader = executor.loader
    # Django 会为 squash 修改图内的 applied_migrations；保留实际行数，再按迁移键比较。
    recorder = executor.recorder
    records = list(recorder.migration_qs.values_list("app", "name")) if recorder.has_table() else []
    history = frozenset(records)
    errors = []
    try:
        loader.check_consistent_history(connection)
    except InconsistentMigrationHistory:
        errors.append("迁移历史依赖不完整")
    for app, leaves in sorted(loader.detect_conflicts().items()):
        errors.append(f"迁移图存在多个叶节点：{app!r} {sorted(leaves)!r}")
    for migration, backwards in executor.migration_plan(loader.graph.leaf_nodes()):
        direction = "回退计划" if backwards else "待执行迁移"
        errors.append(f"{direction}：{migration.app_label!r}.{migration.name!r}")
    known = set(loader.disk_migrations)
    known.update(key for replacement in loader.replacements.values() for key in replacement.replaces)
    for key in sorted(history - known):
        errors.append(f"代码迁移图未识别的历史记录：{key!r}")
    return history, len(records), errors


def inspect_database(name):
    from django.db import connections, transaction

    if name not in DATABASE_NAMES:
        raise ValueError("Unexpected database alias")
    connection = connections[name]
    try:
        with transaction.atomic(using=name):
            with connection.cursor() as cursor:
                # 同一只读快照内读取迁移与索引，不在数据库间共享连接。
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute(
                    "SELECT pg_catalog.current_database(), pg_catalog.current_setting('transaction_read_only')"
                )
                if cursor.fetchone() != (name, "on"):
                    raise ValueError("Unexpected database or transaction mode")
                cursor.execute(INDEX_SQL)
                indexes = {
                    (table, index): Index(definition, valid)
                    for table, index, definition, valid in cursor.fetchall()
                }
            history, migration_count, errors = inspect_migrations(connection)
        return Snapshot(history, indexes, migration_count), errors
    finally:
        connection.close()


def equivalent_array_cast(key, left, right):
    """只接受两个已知谓词的保序、完整、无长度限制的字符串数组转换。"""
    if key not in CAST_EXCEPTIONS:
        return False
    table, index = key
    columns, values = CAST_EXCEPTIONS[key]
    marker = " WHERE ((status)::text = ANY ("
    left_prefix, found_left, left_array = left.partition(marker)
    right_prefix, found_right, right_array = right.partition(marker)
    if not found_left or not found_right or left_prefix != right_prefix:
        return False
    if left_prefix not in {
        f"CREATE UNIQUE INDEX {index} ON {relation} USING btree ({columns})"
        for relation in (table, f"public.{table}")
    }:
        return False
    varchar = ", ".join(f"'{value}'::character varying" for value in values)
    varchar_to_text = ", ".join(f"('{value}'::character varying)::text" for value in values)
    text = ", ".join(f"'{value}'::text" for value in values)
    allowed = {
        f"(ARRAY[{varchar}])::text[]))",
        f"ARRAY[{varchar_to_text}]))",
        f"ARRAY[{text}]))",
    }
    return left_array in allowed and right_array in allowed


def compare_snapshots(snapshots):
    findings = []
    all_indexes = {REQUIRED_INDEX}
    for snapshot in snapshots.values():
        all_indexes.update(snapshot.indexes)
    for name, snapshot in snapshots.items():
        for key in sorted(all_indexes - snapshot.indexes.keys()):
            findings.append(("ERROR", f"{name}: 缺少 public 索引 {key!r}"))
        for key, index in sorted(snapshot.indexes.items()):
            if not index.valid:
                findings.append(("ERROR", f"{name}: public 索引无效或未就绪 {key!r}"))
        required = snapshot.indexes.get(REQUIRED_INDEX)
        if required is not None and required.definition != REQUIRED_INDEX_DEFINITION:
            findings.append(("ERROR", f"{name}: 关键 public 索引 {REQUIRED_INDEX[1]} 定义不符合预期"))
    for (left_name, left), (right_name, right) in combinations(snapshots.items(), 2):
        for from_name, to_name, difference in (
            (left_name, right_name, left.history - right.history),
            (right_name, left_name, right.history - left.history),
        ):
            for key in sorted(difference):
                findings.append(("ERROR", f"迁移历史不同：{key!r} 在 {from_name} 有记录，{to_name} 无记录"))
        for key in sorted(left.indexes.keys() & right.indexes.keys()):
            left_def, right_def = left.indexes[key].definition, right.indexes[key].definition
            if left_def == right_def:
                continue
            if equivalent_array_cast(key, left_def, right_def):
                findings.append(("INFO", f"{left_name} / {right_name}: 已知等价数组转换 {key!r}"))
            else:
                findings.append(("ERROR", f"{left_name} / {right_name}: public 索引定义不同 {key!r}"))
    return findings


class AuditArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse 默认会回显参数值，避免误传的凭据被记录。
        super().error("只支持 --include-production 和 --help")


def main(argv=None):
    parser = AuditArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--include-production", action="store_true", help="同时只读检查 myblog_prod")
    args = parser.parse_args(argv)
    # 防止 libpq 用继承的地址或服务配置覆盖经过审核的文件来源。
    if any(os.environ.get(key) for key in ("PGHOSTADDR", "PGSERVICE")):
        print("[ERROR] 请先清除 PGHOSTADDR / PGSERVICE，再运行审计。", file=sys.stderr)
        return 1
    try:
        targets = database_settings(args.include_production)
    except (OSError, ValueError):
        print(
            "[ERROR] 环境文件无法读取或 PostgreSQL 配置无效。"
            "请检查 .env.test 中的 myblog_dev/test_myblog，"
            "以及（启用时）/etc/myblog/.env.production 中的 myblog_prod。",
            file=sys.stderr,
        )
        return 1
    try:
        setup_django(targets)
    except Exception:
        print("[ERROR] Django 初始化失败；未尝试审计连接。", file=sys.stderr)
        return 1

    snapshots, findings = {}, []
    for name in targets:
        try:
            snapshot, errors = inspect_database(name)
            snapshots[name] = snapshot
            findings.append((
                "INFO",
                f"{name}: 迁移记录数 {snapshot.migration_count}，public 索引数 {len(snapshot.indexes)}",
            ))
            findings.extend(("ERROR", f"{name}: {error}") for error in errors)
        except Exception:
            # 不输出驱动异常：其中可能包含主机、账号或连接参数。
            findings.append(("ERROR", f"{name}: 无法完成只读检查（连接、权限、迁移图或超时）"))
    findings.extend(compare_snapshots(snapshots))
    for level, message in findings:
        print(f"[{level}] {message}", file=sys.stderr if level == "ERROR" else sys.stdout)
    if any(level == "ERROR" for level, _ in findings):
        return 1
    print(f"[OK] {', '.join(snapshots)}：迁移与 public 索引检查通过。")
    return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    sys.exit(main())
