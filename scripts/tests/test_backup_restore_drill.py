"""三端联合备份与恢复演练脚本的离线安全护栏与校验测试。"""

from contextlib import redirect_stdout
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from scripts import backup_restore_drill as drill


class MemoryS3:
    def __init__(self):
        self.buckets = {}
        self.read_failure = None
        self.corrupt_restored_bucket = None
        self.public_buckets = set()
        self.policy_checks = set()
        self.uploads = []

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, *, Bucket):
        if Bucket not in self.buckets:
            raise ClientError({"Error": {"Code": "NoSuchBucket"}}, "ListObjectsV2")
        yield {"Contents": [
            {"Key": key, "Size": len(raw)} for key, (raw, _) in self.buckets[Bucket].items()
        ]}

    def get_object(self, *, Bucket, Key):
        if Bucket == self.read_failure:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        raw, content_type = self.buckets[Bucket][Key]
        if Bucket == self.corrupt_restored_bucket:
            raw = b"x" * len(raw)
        return {"Body": BytesIO(raw), "ContentLength": len(raw), "ContentType": content_type}

    def create_bucket(self, *, Bucket):
        assert Bucket not in self.buckets
        self.buckets[Bucket] = {}

    def get_bucket_policy(self, *, Bucket):
        assert Bucket in self.buckets
        self.policy_checks.add(Bucket)
        if Bucket in self.public_buckets:
            return {"Policy": '{"Statement":[{"Effect":"Allow","Principal":"*","Action":"s3:GetObject"}]}'}
        raise ClientError({"Error": {"Code": "NoSuchBucketPolicy"}}, "GetBucketPolicy")

    def put_object(self, *, Bucket, Key, Body, ContentType=None):
        if Bucket == "myblog-private-drill-tmp":
            assert Bucket in self.policy_checks and Bucket not in self.public_buckets
        self.uploads.append((Bucket, Key, ContentType))
        self.buckets[Bucket][Key] = (Body, ContentType)

    def delete_objects(self, *, Bucket, Delete):
        for item in Delete["Objects"]:
            del self.buckets[Bucket][item["Key"]]
        return {}

    def delete_bucket(self, *, Bucket):
        assert not self.buckets[Bucket]
        del self.buckets[Bucket]


class BackupRestoreDrillSafetyTests(unittest.TestCase):
    def test_assert_safe_drill_targets_rejects_protected_and_non_drill_names(self):
        drill.assert_safe_drill_targets(
            source_pg="myblog_staging",
            source_mongo="myblog_staging",
            source_bucket="myblog-staging",
            target_pg="myblog_drill_tmp",
            target_mongo="myblog_drill_tmp",
            target_bucket="myblog-drill-tmp",
        )

        for bad_pg, bad_mongo, bad_bucket in (
            ("myblog_dev", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("myblog_staging", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("myblog_prod", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("myblog_drill_tmp", "myblog_drill_tmp", "myblog-prod"),
            ("myblog_drill_tmp", "myblog_staging", "myblog-drill-tmp"),
            ("myblog_drill_tmp", "myblog_drill_tmp", "myblog-staging"),
            ("myblog_drill_tmp", "myblog_drill_tmp", "myblog-dev"),
            ("other_db", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("myblog_prod_drill", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("MYBLOG_PROD_DRILL", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("dbname=myblog_dev application_name=drill", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("postgresql://postgres@127.0.0.1/myblog_dev?x=drill", "myblog_drill_tmp", "myblog-drill-tmp"),
            ("myblog_drill_tmp", "myblog_drill_tmp.*", "myblog-drill-tmp"),
            ("myblog_drill_tmp", "myblog_drill_tmp", "myblog_drill_tmp"),
        ):
            with self.assertRaises(ValueError):
                drill.assert_safe_drill_targets(
                    source_pg="myblog_staging",
                    source_mongo="myblog_staging",
                    source_bucket="myblog-staging",
                    target_pg=bad_pg,
                    target_mongo=bad_mongo,
                    target_bucket=bad_bucket,
                )

        cmd = drill.build_mongorestore_command(
            {"MONGO_USER": "root", "MONGO_PASSWORD": "x", "MONGO_AUTH_SOURCE": "admin"},
            source_mongo="myblog_staging",
            target_mongo="myblog_drill_tmp",
            backend="docker",
        )
        self.assertIn("--nsInclude=myblog_staging.*", cmd)
        self.assertIn("--nsFrom=myblog_staging.*", cmd)
        self.assertIn("--nsTo=myblog_drill_tmp.*", cmd)
        self.assertEqual(cmd[0], "docker")

    def test_native_backend_commands_and_prune_old_backups(self):
        cfg = {
            "POSTGRES_HOST": "192.168.20.5",
            "POSTGRES_PORT": "5432",
            "POSTGRES_USER": "myblog_prod_app",
            "POSTGRES_PASSWORD": "secret-app-pw",
            "MONGO_HOST": "192.168.20.5",
            "MONGO_PORT": "27017",
            "MONGO_USER": "root",
            "MONGO_PASSWORD": "secret-mongo-pw",
            "MONGO_AUTH_SOURCE": "admin",
        }
        with patch.object(drill, "_find_native_binary", side_effect=lambda name: f"/usr/local/bin/{name}"):
            self.assertEqual(drill.resolve_backend("auto"), "native")
            pg_cmd, pg_env = drill.build_pg_dump_command(cfg, source_pg="myblog_prod", backend="native")
            self.assertEqual(pg_cmd[0], "/usr/local/bin/pg_dump")
            self.assertIn("--no-owner", pg_cmd)
            self.assertIn("--no-privileges", pg_cmd)
            self.assertNotIn("secret-app-pw", " ".join(pg_cmd))
            self.assertEqual(pg_env["PGPASSWORD"], "secret-app-pw")

            mg_cmd = drill.build_mongorestore_command(
                cfg,
                source_mongo="myblog_prod",
                target_mongo="myblog_drill_tmp",
                backend="native",
            )
            self.assertEqual(mg_cmd[0], "/usr/local/bin/mongorestore")
            self.assertIn("--host", mg_cmd)
            self.assertIn("192.168.20.5", mg_cmd)
            self.assertIn("--nsTo=myblog_drill_tmp.*", mg_cmd)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for name in ("prod_20261201_030000", "prod_20261202_030000", "prod_20261203_030000"):
                d = root / name
                d.mkdir()
                (d / "backup_manifest.json").write_text("{}", encoding="utf-8")
            # 无清单目录与不匹配前缀目录绝不能被误删
            (root / "prod_keep_no_manifest").mkdir()
            other = root / "other_20261201_000000"
            other.mkdir()
            (other / "backup_manifest.json").write_text("{}", encoding="utf-8")

            removed = drill.prune_old_backups(root, keep_last=2, prefix="prod_")
            self.assertEqual(removed, ["prod_20261201_030000"])
            self.assertFalse((root / "prod_20261201_030000").exists())
            self.assertTrue((root / "prod_20261202_030000").exists())
            self.assertTrue((root / "prod_20261203_030000").exists())
            self.assertTrue((root / "prod_keep_no_manifest").exists())
            self.assertTrue(other.exists())

    def test_source_mismatch_aborts_before_cleanup_or_restore(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bdir = Path(tmpdir)
            (bdir / "s3_objects").mkdir()
            (bdir / "postgres.dump").write_bytes(b"pgdata")
            (bdir / "mongo.archive.gz").write_bytes(b"mongodata")
            (bdir / "s3_manifest.json").write_text('{"bucket":"myblog-staging","object_count":0,"total_bytes":0,"objects":[]}', encoding="utf-8")
            (bdir / "backup_manifest.json").write_text(
                '{"source":{"postgres_db":"myblog_staging","mongo_db":"myblog_staging","s3_bucket":"myblog-staging"},'
                '"artifacts":{"postgres_dump":{"file":"postgres.dump","sha256":"'
                + drill._sha256_file(bdir / "postgres.dump")
                + '"},"mongo_archive":{"file":"mongo.archive.gz","sha256":"'
                + drill._sha256_file(bdir / "mongo.archive.gz")
                + '"}}}',
                encoding="utf-8",
            )
            fake_cfg = {
                "POSTGRES_HOST": "127.0.0.1",
                "POSTGRES_PORT": "5432",
                "POSTGRES_DB": "myblog_staging",
                "MONGO_HOST": "127.0.0.1",
                "MONGO_PORT": "27017",
                "MONGO_NAME": "myblog_drill_tmp",
                "S3_BUCKET": "myblog-staging",
            }
            with (
                patch.object(drill, "load_env_config", return_value=fake_cfg),
                patch.object(drill, "_cleanup_drill_targets") as mock_cleanup,
                patch("scripts.backup_restore_drill.subprocess.run") as mock_run,
            ):
                with self.assertRaises(ValueError):
                    drill.run_restore_drill(env_file=".env.staging", backup_dir=bdir)
                mock_cleanup.assert_not_called()
                mock_run.assert_not_called()

    def test_verify_backup_artifacts_detects_tampered_checksum(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bdir = Path(tmpdir)
            (bdir / "s3_objects").mkdir()
            (bdir / "postgres.dump").write_bytes(b"pgdata")
            (bdir / "mongo.archive.gz").write_bytes(b"mongodata")
            (bdir / "s3_objects" / "a.png").write_bytes(b"png")

            (bdir / "s3_manifest.json").write_text(
                '{"bucket":"b","object_count":1,"total_bytes":3,"objects":[{"key":"a.png","rel_path":"a.png","size":3,"sha256":"'
                + drill._sha256_file(bdir / "s3_objects" / "a.png")
                + '"}]}',
                encoding="utf-8",
            )
            (bdir / "backup_manifest.json").write_text(
                '{"source":{"postgres_db":"s","mongo_db":"s","s3_bucket":"s"},"artifacts":{"postgres_dump":{"file":"postgres.dump","sha256":"'
                + drill._sha256_file(bdir / "postgres.dump")
                + '"},"mongo_archive":{"file":"mongo.archive.gz","sha256":"'
                + drill._sha256_file(bdir / "mongo.archive.gz")
                + '"}}}',
                encoding="utf-8",
            )
            drill._verify_backup_artifacts(bdir)

            (bdir / "postgres.dump").write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                drill._verify_backup_artifacts(bdir)

    def test_s3_path_traversal_endpoint_mismatch_and_cleanup_guard(self):
        for unsafe_key in ("../escape.png", "a/../b.png", "/abs.png", "a\\b.png", ""):
            with self.assertRaises(ValueError):
                drill._safe_s3_rel_path(unsafe_key)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir) / "s3_objects"
            base.mkdir()
            with self.assertRaises(ValueError):
                drill._resolve_under_base(base, "../outside.txt")

        with self.assertRaises(ValueError):
            drill._assert_local_docker_endpoints({"POSTGRES_HOST": "10.0.0.8", "POSTGRES_PORT": "5432"})
        with self.assertRaises(ValueError):
            drill._assert_local_docker_endpoints({"POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "5432", "MONGO_HOST": "10.0.0.8", "MONGO_PORT": "27017"})
        with self.assertRaises(ValueError):
            drill._cleanup_drill_targets(
                {"POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "5432", "MONGO_HOST": "127.0.0.1", "MONGO_PORT": "27017"},
                source_pg="myblog_staging",
                source_mongo="myblog_staging",
                source_bucket="myblog-staging",
                target_pg="myblog_staging",
                target_mongo="myblog_drill_tmp",
                target_bucket="myblog-drill-tmp",
            )


class DualBucketDrillTests(unittest.TestCase):
    public_bucket = "myblog-prod"
    private_bucket = "myblog-prod-private"
    public_target = "myblog-drill-tmp"
    private_target = "myblog-private-drill-tmp"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old = self.root / "prod_20000101_000000"
        self.old.mkdir()
        (self.old / "backup_manifest.json").write_text("{}", encoding="utf-8")
        self.cfg = {
            "POSTGRES_DB": "myblog_prod",
            "MONGO_NAME": "myblog_prod",
            "S3_BUCKET": self.public_bucket,
            "S3_PRIVATE_BUCKET": self.private_bucket,
        }
        self.s3 = MemoryS3()
        self.s3.buckets = {
            self.public_bucket: {key: (key.encode(), "image/png")
                                 for key in ("originals/cover.png", "images/cover.thumb.png", "documents/a.pdf")},
            self.private_bucket: {key: (key.encode(), "image/png")
                                  for key in ("p/o/original.png", "p/r/thumb.png")},
        }
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE wagtailcore_page (id, live, live_revision_id);
            CREATE TABLE blog_blogpage (page_ptr_id);
            CREATE TABLE wagtailcore_revision (id, content);
            CREATE TABLE analytics_pageanalyticstotal (total_pv);
            CREATE TABLE comments_comment (id);
            CREATE TABLE media_library_customimage (file, storage_key);
            CREATE TABLE media_library_customrendition (file);
            CREATE TABLE media_library_customdocument (storage_key);
            INSERT INTO media_library_customimage VALUES ('originals/cover.png', ''), ('p/o/original.png', '');
            INSERT INTO media_library_customrendition VALUES ('images/cover.thumb.png'), ('p/r/thumb.png');
            INSERT INTO media_library_customdocument VALUES ('documents/a.pdf'), (NULL);
        """)
        mongo = MagicMock()
        mongo.__getitem__.return_value.__getitem__.return_value.count_documents.return_value = 0
        self.commands = []
        self.make_s3_client = drill._make_s3_client
        for name, kwargs in (
            ("load_env_config", {"return_value": self.cfg}),
            ("_make_s3_client", {"return_value": self.s3}),
            ("_pg_connect", {"side_effect": self.connect}),
            ("_mongo_client", {"return_value": mongo}),
        ):
            self.enterContext(patch.object(drill, name, **kwargs))
        self.enterContext(patch.object(drill.subprocess, "run", side_effect=self.run_command))
        self.stdout = self.enterContext(redirect_stdout(StringIO()))

    def connect(self, cfg, dbname):
        conn = MagicMock()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor = self.db.cursor()
        self.addCleanup(cursor.close)

        def execute(query, params=()):
            query = query if isinstance(query, str) else query.as_string()
            if query == "SELECT to_regclass(%s)":
                cursor.execute("SELECT name FROM sqlite_master WHERE name = ?", (params[0].removeprefix("public."),))
                cur.fetchone.side_effect = lambda: cursor.fetchone() or (None,)
            elif query == "SELECT pg_export_snapshot()":
                cursor.execute("SELECT '00000003-0000000A-1'")
            elif query.startswith(("SET TRANSACTION ", "CREATE DATABASE ", "DROP DATABASE ", "SELECT pg_terminate_backend")):
                return
            else:
                cursor.execute(query.replace('"public".', "").replace("public.", ""))

        cur.execute.side_effect = execute
        cur.fetchone.side_effect = lambda: cursor.fetchone()
        cur.fetchall.side_effect = cursor.fetchall
        return conn

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        if "stdout" in kwargs:
            kwargs["stdout"].write(b"dump-bytes")
        return SimpleNamespace(returncode=0, stderr=b"")

    def cli(self, *extra):
        with patch.object(drill.sys, "argv", [
            "backup_restore_drill.py", "--backend", "docker", "--backup", "--backup-root",
            str(self.root), "--backup-prefix", "prod_", "--keep-last", "1", *extra,
        ]):
            return drill.main()

    def assert_no_success_marker(self):
        self.assertEqual(list(self.root.glob("*/backup_manifest.json")), [self.old / "backup_manifest.json"])

    def test_dual_bucket_backup_and_drill_cover_file_fields_and_storage_key(self):
        self.assertEqual(self.cli("--drill-restore"), 0)
        output = json.loads(self.stdout.getvalue())
        backup_dir = Path(output["backup_dir"])
        manifest = json.loads((backup_dir / "s3_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], 2)
        self.assertEqual({role: bucket["bucket"] for role, bucket in manifest["buckets"].items()},
                         {"default": self.public_bucket, "private": self.private_bucket})
        for role, source in (("default", self.public_bucket), ("private", self.private_bucket)):
            entries = {item["key"]: item for item in manifest["buckets"][role]["objects"]}
            self.assertEqual(set(entries), set(self.s3.buckets[source]))
            for key, (raw, content_type) in self.s3.buckets[source].items():
                self.assertEqual((backup_dir / "rustfs" / role / key).read_bytes(), raw)
                self.assertEqual(entries[key]["size"], len(raw))
                self.assertEqual(entries[key]["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(entries[key]["content_type"], content_type)
        self.assertIn("--snapshot=00000003-0000000A-1", self.commands[0])
        self.assertEqual(output["restore_drill"]["rustfs"]["referenced_storage_keys"], 5)
        self.assertIn((self.private_target, "p/o/original.png", "image/png"), self.s3.uploads)
        self.assertIn((self.private_target, "p/r/thumb.png", "image/png"), self.s3.uploads)
        self.assertNotIn(self.public_target, self.s3.buckets)
        self.assertNotIn(self.private_target, self.s3.buckets)
        self.assertFalse(self.old.exists())

    def test_private_target_guard_rejects_prod_and_source_or_target_collisions(self):
        args = dict(source_pg="myblog_prod", source_mongo="myblog_prod", source_bucket="public-source-drill",
                    source_private_bucket="private-source-drill", target_pg="myblog_drill_tmp",
                    target_mongo="myblog_drill_tmp", target_bucket=self.public_target)
        drill.assert_safe_drill_targets(**args, target_private_bucket=self.private_target)
        for name in ("myblog-prod-private-drill", self.public_target,
                     args["source_bucket"], args["source_private_bucket"]):
            with self.subTest(name=name), self.assertRaises(ValueError):
                drill.assert_safe_drill_targets(**args, target_private_bucket=name)
        args["target_bucket"] = args["source_private_bucket"]
        with self.assertRaises(ValueError):
            drill.assert_safe_drill_targets(**args, target_private_bucket=self.private_target)

    def test_private_credentials_fall_back_individually_and_use_shared_region(self):
        self.cfg.update(S3_ACCESS_KEY_ID="default-key", S3_SECRET_ACCESS_KEY="default-secret",
                        S3_PRIVATE_ACCESS_KEY_ID="private-key", S3_PRIVATE_SECRET_ACCESS_KEY="",
                        S3_REGION_NAME="drill-region", S3_ENDPOINT_URL="http://example.invalid")
        # DualBucketDrillTests 模拟网络客户端；这里只拦截 boto3 的客户端构造。
        with patch.object(drill.boto3, "client") as client:
            make_client = self.make_s3_client
            make_client(self.cfg, "private")
            args = client.call_args.kwargs
            self.assertEqual(args["aws_access_key_id"], "private-key")
            self.assertEqual(args["aws_secret_access_key"], "default-secret")
            self.assertEqual(args["region_name"], "drill-region")
            self.assertEqual(args["endpoint_url"], "http://example.invalid")
            self.cfg.update(S3_PRIVATE_ACCESS_KEY_ID="", S3_PRIVATE_SECRET_ACCESS_KEY="private-secret")
            make_client(self.cfg, "private")
            self.assertEqual(client.call_args.kwargs["aws_access_key_id"], "default-key")
            self.assertEqual(client.call_args.kwargs["aws_secret_access_key"], "private-secret")

    def test_private_file_reference_with_no_distinct_private_bucket_never_rotates(self):
        for name in ("", self.public_bucket):
            with self.subTest(name=name):
                self.cfg["S3_PRIVATE_BUCKET"] = name
                with self.assertRaisesRegex(ValueError, "S3_PRIVATE_BUCKET"):
                    self.cli()
                self.assert_no_success_marker()
                self.assertEqual(self.commands, [])

    def test_private_source_read_failure_never_rotates(self):
        self.s3.read_failure = self.private_bucket
        with self.assertRaises(ClientError):
            self.cli()
        self.assert_no_success_marker()

    def test_private_bucket_operational_sentinel_is_backed_up_without_becoming_a_sql_reference(self):
        key = ".myblog-private-media-sentinel"
        self.s3.buckets[self.private_bucket][key] = (b"probe", "text/plain")
        self.assertEqual(self.cli("--drill-restore"), 0)
        self.assertIn((self.private_target, key, "text/plain"), self.s3.uploads)
        report = json.loads(self.stdout.getvalue())["restore_drill"]["rustfs"]["by_role"]["private"]
        self.assertEqual(report["expected_manifest_objects"], 3)
        self.assertEqual(report["referenced_storage_keys"], 2)

    def test_missing_private_source_object_never_rotates(self):
        del self.s3.buckets[self.private_bucket]["p/r/thumb.png"]
        with self.assertRaisesRegex(ValueError, "p/r/thumb.png"):
            self.cli()
        self.assert_no_success_marker()

    def test_private_backup_file_hash_failure_never_rotates(self):
        real_write = Path.write_bytes

        def corrupt_private_file(path, data):
            return real_write(path, b"x" * len(data) if path.name == "original.png" else data)

        with patch.object(Path, "write_bytes", corrupt_private_file):
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                self.cli()
        self.assert_no_success_marker()

    def test_private_restored_read_failure_never_rotates_and_cleans_both_buckets(self):
        self.s3.read_failure = self.private_target
        with self.assertRaises(ClientError):
            self.cli("--drill-restore")
        self.assert_no_success_marker()
        self.assertNotIn(self.public_target, self.s3.buckets)
        self.assertNotIn(self.private_target, self.s3.buckets)

    def test_private_restored_hash_failure_never_rotates_and_cleans_both_buckets(self):
        self.s3.corrupt_restored_bucket = self.private_target
        self.assertEqual(self.cli("--drill-restore"), 1)
        self.assert_no_success_marker()
        self.assertNotIn(self.public_target, self.s3.buckets)
        self.assertNotIn(self.private_target, self.s3.buckets)
        self.assertIn("p/r/thumb.png", json.loads(self.stdout.getvalue())["restore_drill"]["rustfs"]["hash_mismatch_keys"])

    def test_public_private_drill_policy_fails_before_private_upload_and_cleans_both(self):
        self.s3.public_buckets.add(self.private_target)
        with self.assertRaisesRegex(ValueError, "policy"):
            self.cli("--drill-restore")
        self.assert_no_success_marker()
        self.assertFalse(any(bucket == self.private_target for bucket, _, _ in self.s3.uploads))
        self.assertNotIn(self.public_target, self.s3.buckets)
        self.assertNotIn(self.private_target, self.s3.buckets)

    def test_private_reference_must_not_be_satisfied_by_default_bucket(self):
        self.s3.buckets[self.public_bucket]["p/r/thumb.png"] = self.s3.buckets[self.private_bucket].pop("p/r/thumb.png")
        with self.assertRaisesRegex(ValueError, "p/r/thumb.png"):
            self.cli()
        self.assert_no_success_marker()

    def test_single_bucket_without_private_references_is_compatible(self):
        self.cfg.pop("S3_PRIVATE_BUCKET")
        self.remove_private_references()
        self.assertEqual(self.cli("--drill-restore"), 0)
        output = json.loads(self.stdout.getvalue())
        manifest = json.loads((Path(output["backup_dir"]) / "s3_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["buckets"]), {"default"})
        self.assertEqual(output["restore_drill"]["rustfs"]["referenced_storage_keys"], 3)
        self.assertNotIn(self.private_target, self.s3.policy_checks)

    def remove_private_references(self):
        self.db.execute("DELETE FROM media_library_customimage WHERE file = 'p/o/original.png'")
        self.db.execute("DELETE FROM media_library_customrendition WHERE file = 'p/r/thumb.png'")

    def test_legacy_backup_restores_as_default_only_after_private_bucket_is_configured(self):
        self.remove_private_references()
        backup_dir = self.old
        artifacts = {}
        for name, filename in (("postgres_dump", "postgres.dump"), ("mongo_archive", "mongo.archive.gz")):
            (backup_dir / filename).write_bytes(b"legacy")
            artifacts[name] = {"file": filename, "sha256": hashlib.sha256(b"legacy").hexdigest()}
        objects = []
        for key, (raw, content_type) in self.s3.buckets[self.public_bucket].items():
            target = backup_dir / "s3_objects" / key
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            objects.append({"key": key, "rel_path": key, "size": len(raw), "content_type": content_type,
                            "sha256": hashlib.sha256(raw).hexdigest()})
        (backup_dir / "s3_manifest.json").write_text(json.dumps({
            "bucket": self.public_bucket, "object_count": len(objects),
            "total_bytes": sum(item["size"] for item in objects), "objects": objects,
        }), encoding="utf-8")
        (backup_dir / "backup_manifest.json").write_text(json.dumps({
            "source": {"postgres_db": "myblog_prod", "mongo_db": "myblog_prod", "s3_bucket": self.public_bucket},
            "artifacts": artifacts,
        }), encoding="utf-8")
        report = drill.run_restore_drill(env_file="unused", backup_dir=backup_dir, backend="docker")
        self.assertTrue(report["passed"])
        self.assertEqual(set(report["rustfs"]["by_role"]), {"default"})

    def test_both_cleanup_attempts_run_even_when_default_bucket_delete_fails(self):
        self.s3.buckets[self.public_target] = {"image.png": (b"image", "image/png")}
        self.s3.buckets[self.private_target] = {"p/o/original.png": (b"image", "image/png")}
        delete = self.s3.delete_objects

        def delete_with_errors(*, Bucket, Delete):
            if Bucket == self.public_target:
                return {"Errors": [{"Key": "image.png", "Code": "AccessDenied"}]}
            return delete(Bucket=Bucket, Delete=Delete)

        with patch.object(self.s3, "delete_objects", side_effect=delete_with_errors):
            with self.assertRaises(ExceptionGroup):
                drill._cleanup_drill_targets(
                    self.cfg, source_pg="myblog_prod", source_mongo="myblog_prod",
                    source_bucket=self.public_bucket, target_pg="myblog_drill_tmp",
                    target_mongo="myblog_drill_tmp", target_bucket=self.public_target,
                    target_private_bucket=self.private_target,
                )
        self.assertIn(self.public_target, self.s3.buckets)
        self.assertNotIn(self.private_target, self.s3.buckets)

    def test_restore_rejects_missing_private_manifest_before_cleanup(self):
        backup_dir = self.root / "candidate"
        drill.run_backup(env_file="unused", backup_dir=backup_dir, backend="docker")
        s3_path = backup_dir / "s3_manifest.json"
        s3_manifest = json.loads(s3_path.read_text(encoding="utf-8"))
        del s3_manifest["buckets"]["private"]
        s3_path.write_text(json.dumps(s3_manifest), encoding="utf-8")
        backup_path = backup_dir / "backup_manifest.json"
        backup_manifest = json.loads(backup_path.read_text(encoding="utf-8"))
        backup_manifest["artifacts"]["s3_manifest"]["sha256"] = hashlib.sha256(s3_path.read_bytes()).hexdigest()
        backup_path.write_text(json.dumps(backup_manifest), encoding="utf-8")
        self.s3.buckets[self.public_target] = {"keep.txt": (b"existing", "text/plain")}
        with self.assertRaisesRegex(ValueError, "桶清单"):
            drill.run_restore_drill(env_file="unused", backup_dir=backup_dir, backend="docker")
        self.assertIn("keep.txt", self.s3.buckets[self.public_target])
