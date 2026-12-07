"""Production pilot must be explicitly enabled and scoped without turning on DEBUG."""
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from unittest import TestCase


class ProductionHTMLEmbedSettingsTests(TestCase):
    def load(self, *, flag='', scope=''):
        env = os.environ.copy()
        env.update({
            'MYBLOG_ENV_FILE': '.nonexistent-production-settings-test.env',
            'DJANGO_SECRET_KEY': secrets.token_urlsafe(64),
            'ALLOWED_HOSTS': 'localhost',
            'MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED': flag,
            'MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE': scope,
        })
        return subprocess.run(
            [sys.executable, '-B', '-c', (
                'import json; import myblog.settings.production as s; '
                'print(json.dumps([s.DEBUG, s.MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED, '
                's.MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE]))'
            )], cwd=Path(__file__).resolve().parents[1], env=env,
            capture_output=True, text=True, check=False,
        )

    def test_off_and_unbound_by_default(self):
        result = self.load()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [False, False, {}])

    def test_production_preview_enable_does_not_require_import_scope(self):
        result = self.load(flag='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [False, True, {}])

    def test_explicit_scope_is_an_object(self):
        result = self.load(flag='true', scope='{"parent_id":356}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [False, True, {'parent_id': 356}])

    def test_bad_scope_does_not_echo_environment_value(self):
        result = self.load(flag='true', scope='["must-not-echo-invalid-scope"]')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE must be a JSON object', result.stderr)
        self.assertNotIn('must-not-echo-invalid-scope', result.stderr)
