from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from django.db.migrations.exceptions import InconsistentMigrationHistory

from scripts import check_database_consistency as audit


WORKFLOW = ("wagtailcore_workflowstate", "unique_in_progress_workflow")
AVATAR = ("identity_avatarpurgetask", "uniq_active_avatar_purge_task")
ARRAY_CAST = "(ARRAY['in_progress'::character varying, 'needs_changes'::character varying])::text[]"
ELEMENT_CAST = "ARRAY[('in_progress'::character varying)::text, ('needs_changes'::character varying)::text]"
GIN_DEFINITION = (
    "CREATE INDEX disc_chunk_norm_trgm_gin ON public.discovery_publishedsearchchunk "
    "USING gin (normalized_text gin_trgm_ops)"
)


def index_definition(key, columns, array):
    table, name = key
    return f"CREATE UNIQUE INDEX {name} ON public.{table} USING btree ({columns}) WHERE ((status)::text = ANY ({array}))"


def snapshot(indexes=None, history=()):
    indexes = {} if indexes is None else indexes.copy()
    indexes.setdefault(audit.REQUIRED_INDEX, audit.Index(GIN_DEFINITION, True))
    return audit.Snapshot(frozenset(history), indexes, len(history))


class DatabaseConsistencyTests(TestCase):
    def test_targets_from_explicit_files_not_process_environment(self):
        with TemporaryDirectory() as tmp:
            test_env = Path(tmp) / ".env.test"
            prod_env = Path(tmp) / ".env.production"
            env = (
                "POSTGRES_DB=myblog_dev\nPOSTGRES_TEST_DB=test_myblog\n"
                "POSTGRES_HOST=test.invalid\nPOSTGRES_PORT=5432\n"
                "POSTGRES_USER=audit_user\nPOSTGRES_PASSWORD='fixture-${UNCHANGED}'\n"
            )
            test_env.write_text(env, encoding="utf-8")
            with patch.multiple(audit, TEST_ENV=test_env, PRODUCTION_ENV=prod_env), patch.dict(
                "os.environ", {"POSTGRES_DB": "other", "POSTGRES_HOST": "other.invalid"}
            ):
                targets = audit.database_settings(False)  # Production file does not exist.
                self.assertEqual(list(targets), ["myblog_dev", "test_myblog"])
                self.assertEqual(targets["myblog_dev"]["HOST"], "test.invalid")
                self.assertEqual(targets["test_myblog"]["NAME"], "test_myblog")
                self.assertEqual(targets["test_myblog"]["PASSWORD"], "fixture-${UNCHANGED}")
                self.assertIn("default_transaction_read_only=on", targets["myblog_dev"]["OPTIONS"]["options"])
                prod_env.write_text(env.replace("myblog_dev", "myblog_prod"), encoding="utf-8")
                self.assertIn("myblog_prod", audit.database_settings(True))
                prod_env.write_text(env, encoding="utf-8")
                with self.assertRaises(ValueError):
                    audit.database_settings(True)
                test_env.write_text(env.replace("test_myblog", "myblog_test"), encoding="utf-8")
                with self.assertRaises(ValueError):
                    audit.database_settings(False)

    def test_limited_array_cast_exception(self):
        for key, columns, old, new in (
            (WORKFLOW, "base_content_type_id, object_id", ARRAY_CAST, ELEMENT_CAST),
            (
                AVATAR,
                "storage_namespace, storage_key",
                "(ARRAY['pending'::character varying, 'processing'::character varying, "
                "'blocked'::character varying, 'failed'::character varying])::text[]",
                "ARRAY['pending'::text, 'processing'::text, 'blocked'::text, 'failed'::text]",
            ),
        ):
            with self.subTest(key=key):
                left = index_definition(key, columns, old)
                right = index_definition(key, columns, new)
                self.assertTrue(audit.equivalent_array_cast(key, left, right))
                self.assertFalse(audit.equivalent_array_cast(key, left, right.replace(columns, "status")))
                self.assertFalse(audit.equivalent_array_cast(key, left, right.replace("ANY", "ALL")))
                self.assertFalse(audit.equivalent_array_cast(key, left, right.replace("::text", "::varchar(1)")))
                self.assertFalse(audit.equivalent_array_cast(key, left, right.replace("ARRAY[", "ARRAY['x', ")))
                self.assertFalse(audit.equivalent_array_cast(
                    key, left.replace(" UNIQUE", ""), right.replace(" UNIQUE", ""),
                ))
                self.assertFalse(audit.equivalent_array_cast((key[0], "other_index"), left, right))
                self.assertFalse(audit.equivalent_array_cast(("other_table", key[1]), left, right))

    def test_required_index_missing_everywhere_is_still_an_error(self):
        names = ["myblog_dev", "test_myblog", "myblog_prod"]
        findings = audit.compare_snapshots({name: audit.Snapshot(frozenset(), {}, 0) for name in names})
        self.assertEqual(len(findings), 3)
        for name, (level, message) in zip(names, findings, strict=True):
            self.assertEqual(level, "ERROR")
            self.assertIn(name, message)
            self.assertIn(audit.REQUIRED_INDEX[1], message)

    def test_required_index_with_same_wrong_definition_everywhere_is_an_error(self):
        names = ("myblog_dev", "test_myblog", "myblog_prod")
        self.assertEqual(audit.compare_snapshots({name: snapshot() for name in names}), [])
        for wrong in (
            GIN_DEFINITION.replace("USING gin (normalized_text gin_trgm_ops)", "USING btree (normalized_text)"),
            GIN_DEFINITION.replace("normalized_text", "plain_text"),
            GIN_DEFINITION.replace("gin_trgm_ops", "gin_other_ops"),
            GIN_DEFINITION + " WHERE (normalized_text IS NOT NULL)",
        ):
            with self.subTest(definition=wrong):
                inspected = snapshot({audit.REQUIRED_INDEX: audit.Index(wrong, True)})
                findings = audit.compare_snapshots(dict.fromkeys(names, inspected))
                self.assertEqual(len(findings), 3)
                for name, (level, message) in zip(names, findings, strict=True):
                    self.assertEqual(level, "ERROR")
                    self.assertIn(f"{name}: 关键 public 索引 disc_chunk_norm_trgm_gin", message)
                    self.assertNotIn(wrong, message)

    def test_history_missing_invalid_and_definition_drift(self):
        missing = ("example", "missing_index")
        invalid = ("example", "invalid_index")
        changed = ("example", "changed_index")
        left = index_definition(WORKFLOW, "base_content_type_id, object_id", ARRAY_CAST)
        right = index_definition(WORKFLOW, "base_content_type_id, object_id", ELEMENT_CAST)
        findings = audit.compare_snapshots(
            {
                "myblog_dev": snapshot(
                    {missing: audit.Index("x", True), invalid: audit.Index("y", False),
                     changed: audit.Index("secret-definition", True), WORKFLOW: audit.Index(left, True)},
                    [("example", "0001_initial")],
                ),
                "test_myblog": snapshot(
                    {invalid: audit.Index("y", True), changed: audit.Index("z", True),
                     WORKFLOW: audit.Index(right, True)},
                ),
            }
        )
        self.assertEqual([level for level, _ in findings].count("ERROR"), 4)
        self.assertEqual([level for level, _ in findings].count("INFO"), 1)
        self.assertNotIn("secret-definition", repr(findings))

    def test_migrations_keep_raw_history_and_use_django_plan(self):
        replaced = ("example", "0001_replaced")
        unknown = ("example", "0002_unknown")
        pending = ("example", "0003_pending")
        with patch("django.db.migrations.executor.MigrationExecutor") as factory:
            executor = factory.return_value
            executor.recorder.has_table.return_value = True
            executor.recorder.migration_qs.values_list.return_value = [replaced, replaced, unknown]
            executor.loader.replacements = {"squashed": SimpleNamespace(replaces=[replaced])}
            executor.loader.disk_migrations = {pending: None}
            executor.loader.detect_conflicts.return_value = {}
            executor.loader.check_consistent_history.side_effect = InconsistentMigrationHistory("private details")
            executor.migration_plan.return_value = [(SimpleNamespace(app_label=pending[0], name=pending[1]), False)]
            history, count, errors = audit.inspect_migrations(object())
        self.assertEqual(history, {replaced, unknown})
        self.assertEqual(count, 3)
        self.assertEqual(len(errors), 3)
        self.assertIn("0003_pending", " ".join(errors))
        self.assertIn("0002_unknown", " ".join(errors))
        self.assertNotIn("0001_replaced", " ".join(errors))
        self.assertNotIn("private details", " ".join(errors))

    def test_wrong_database_or_read_write_mode_stops_before_catalog_reads(self):
        for server_state in (("myblog_prod", "on"), ("myblog_dev", "off")):
            with self.subTest(server_state=server_state):
                connection = MagicMock()
                cursor = connection.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = server_state
                with patch("django.db.connections", {"myblog_dev": connection}), patch(
                    "django.db.transaction.atomic", return_value=nullcontext()
                ), patch.object(audit, "inspect_migrations") as inspect:
                    with self.assertRaises(ValueError):
                        audit.inspect_database("myblog_dev")
                sql = [call.args[0] for call in cursor.execute.call_args_list]
                self.assertEqual(len(sql), 2)
                self.assertTrue(sql[0].endswith("READ ONLY"))
                self.assertIn("current_database()", sql[1])
                inspect.assert_not_called()
                connection.close.assert_called_once()

    def test_cli_prints_migration_and_index_counts_for_each_database(self):
        names = ("myblog_dev", "test_myblog", "myblog_prod")
        inspected = snapshot({("fixture_table", "other_idx"): audit.Index("fixture", True)}, [
            ("fixture", "0001"), ("fixture", "0002"), ("fixture", "0003"),
        ])
        with patch.object(audit, "database_settings", return_value=dict.fromkeys(names)), patch.object(
            audit, "setup_django"
        ), patch.object(
            audit, "inspect_database", return_value=(inspected, [])
        ), redirect_stdout(StringIO()) as stdout:
            self.assertEqual(audit.main(["--include-production"]), 0)
        for name in names:
            self.assertIn(f"{name}: 迁移记录数 3，public 索引数 2", stdout.getvalue())

    def test_cli_does_not_print_driver_error_and_fails_nonzero(self):
        stdout, stderr = StringIO(), StringIO()
        with patch.object(audit, "database_settings", return_value={"myblog_dev": {}}), patch.object(
            audit, "setup_django"
        ), patch.object(
            audit, "inspect_database", side_effect=RuntimeError("secret-dsn")
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(audit.main([]), 1)
        self.assertIn("myblog_dev", stderr.getvalue())
        self.assertNotIn("secret-dsn", stdout.getvalue() + stderr.getvalue())

    def test_cli_rejects_abbreviated_production_flag_before_configuration(self):
        with patch.object(audit, "database_settings") as config, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as result:
                audit.main(["--include-prod"])
        self.assertEqual(result.exception.code, 2)
        config.assert_not_called()
