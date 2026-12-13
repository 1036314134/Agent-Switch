"""Tests for private-file exclusions and redacted Git content inspection."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'check-secrets.py'
SPEC = importlib.util.spec_from_file_location('git_privacy', SCRIPT)
privacy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(privacy)


class PrivacyRulesTests(unittest.TestCase):
    def test_runtime_and_generated_directories_are_blocked(self):
        for folder in ('.runtime', '.scratch', '.task-tmp', '.test-tmp', '.test-ui',
                       '.venv', 'dist', 'build', 'secrets', 'profiles', 'backups'):
            with self.subTest(folder=folder):
                self.assertTrue(privacy.scan_blob(folder + '/sample.json', b'{}'))

    def test_common_private_files_are_blocked(self):
        for name in ('auth.json', 'state.json', 'research-tasks.json', 'credentials.json', 'Cookies',
                     'usage.sqlite3', 'usage.sqlite3-wal', 'session.jsonl.zst',
                     'saved.dpapi', '.env', '.env.local', 'private.key'):
            with self.subTest(name=name):
                self.assertTrue(privacy.private_path(name))

    def test_code_and_example_configuration_remain_allowed(self):
        for name in ('agent_switch/storage.py', 'tests/test_core.py',
                     'browser-extension/agentrouter/manifest.json', '.env.example'):
            with self.subTest(name=name):
                self.assertEqual([], privacy.scan_blob(name, b'# public example\n'))

    def test_common_secret_tokens_are_detected_even_in_tests(self):
        values = ['sk-' + 'A' * 32, 'ghp_' + 'B' * 36,
                  'AIza' + 'C' * 35, 'AKIA' + 'D' * 16]
        for value in values:
            with self.subTest(prefix=value[:4]):
                self.assertTrue(privacy.scan_blob('tests/sample.py', value.encode()))

    def test_jwt_credentials_are_detected(self):
        value = 'eyJ' + 'a' * 12 + '.' + 'b' * 16 + '.' + 'c' * 16
        self.assertTrue(privacy.scan_blob('src.py', value.encode()))

    def test_private_keys_are_detected(self):
        value = '-----BEGIN ' + 'PRIVATE KEY-----'
        self.assertTrue(privacy.scan_blob('src.py', value.encode()))

    def test_credentials_embedded_in_urls_are_detected(self):
        value = 'https://account:' + 'synthetic-password' + '@service.example.test/'
        self.assertTrue(privacy.scan_blob('src.py', value.encode()))

    def test_reserved_host_url_fixtures_are_allowed_only_in_tests(self):
        value = 'https://account:' + 'synthetic-password' + '@service.example.test/'
        self.assertEqual([], privacy.scan_blob('tests/sample.py', value.encode()))
        self.assertTrue(privacy.scan_blob('src.py', value.encode()))
        real_host = value.replace('service.example.test', 'service.private.tld')
        self.assertTrue(privacy.scan_blob('tests/sample.py', real_host.encode()))

    def test_negative_credential_sentinels_are_scoped_to_tests(self):
        content = ('credential="' + 'should-not-reach-anywhere' + '"').encode()
        self.assertEqual([], privacy.scan_blob('tests/sample.py', content))
        self.assertTrue(privacy.scan_blob('src.py', content))

    def test_non_example_email_is_detected(self):
        value = 'account@' + 'service.private.tld'
        self.assertTrue(privacy.scan_blob('src.py', value.encode()))

    def test_example_emails_and_user_placeholders_are_allowed(self):
        values = ('account@example.test', 'account@example.com',
                  'C:/Users/<user>/data', '/home/username/data')
        for value in values:
            with self.subTest(value=value):
                self.assertEqual([], privacy.scan_blob('docs/example.md', value.encode()))

    def test_machine_specific_user_directories_are_detected(self):
        values = ['C:/' + 'Users/' + 'PrivateOwner/data',
                  '/home/' + 'PrivateOwner/data']
        for value in values:
            with self.subTest(style=value[:2]):
                self.assertTrue(privacy.scan_blob('src.py', value.encode()))

    def test_long_high_entropy_credential_literals_are_detected(self):
        value = 'aB7cD9eF2gH4jK6mN8pQ0rS3tU5vW1xY'
        content = 'api_key="' + value + '"'
        self.assertTrue(privacy.scan_blob('src.py', content.encode()))

    def test_explicit_placeholder_credentials_are_allowed(self):
        content = b'api_key="<replace-with-your-key>"'
        self.assertEqual([], privacy.scan_blob('docs/example.md', content))

    def test_binary_data_requires_review_except_known_icon_signatures(self):
        self.assertTrue(privacy.scan_blob('unreviewed.dat', b'\0binary'))
        self.assertEqual([], privacy.scan_blob('assets/app.ico', b'\0\0\1\0icon'))
        self.assertEqual([], privacy.scan_blob('web/codex.png', b'\x89PNG\r\n\x1a\nicon'))

    def test_renaming_secret_text_to_an_icon_does_not_bypass_checks(self):
        value = ('sk-' + 'A' * 32).encode()
        self.assertTrue(privacy.scan_blob('assets/app.ico', value))

    def test_findings_contain_locations_and_types_without_values(self):
        value = 'sk-' + 'A' * 32
        result = privacy.scan_blob('src.py', ('safe\n' + value).encode())
        self.assertEqual(result[0][0], 2)
        self.assertNotIn(value, repr(result))

    def test_history_checks_shared_blob_under_every_path(self):
        revision = 'a' * 40
        object_id = 'b' * 40
        tree = (f'100644 blob {object_id}\tsrc.py\0'
                f'100644 blob {object_id}\t.runtime/state.json\0').encode()

        def fake_git(root, *args):
            if args[0] == 'rev-list':
                return (revision + '\n').encode()
            if args[0] == 'ls-tree':
                return tree
            if args[0] == 'cat-file':
                return b'{}'
            raise AssertionError(args[0])

        with mock.patch.object(privacy, 'git', side_effect=fake_git):
            versions = list(privacy.candidates(ROOT, 'history'))
        self.assertEqual(len(versions), 2)
        self.assertTrue(privacy.scan_blob(*versions[1]))


@unittest.skipUnless(shutil.which('git'), 'Git is required for staged-content verification')
class StagedContentTests(unittest.TestCase):
    def test_scans_staged_blob_and_redacts_blocked_content(self):
        parent = ROOT / '.test-tmp'
        parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='git-privacy-', dir=parent) as directory:
            work = Path(directory).resolve()
            self.assertTrue(work.is_relative_to(parent.resolve()))
            subprocess.run(['git', 'init', '--quiet'], cwd=work, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            source = work / 'sample.py'
            source.write_text('# safe\n', encoding='utf-8')
            subprocess.run(['git', 'add', '--', 'sample.py'], cwd=work, check=True)
            value = 'sk-' + 'A' * 32
            source.write_text(value, encoding='utf-8')
            result = subprocess.run([sys.executable, '-X', 'utf8', str(SCRIPT), '--staged'],
                                    cwd=work, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, 0, result.stderr)
            subprocess.run(['git', 'add', '--', 'sample.py'], cwd=work, check=True)
            source.write_text('# safe again\n', encoding='utf-8')
            result = subprocess.run([sys.executable, '-X', 'utf8', str(SCRIPT), '--staged'],
                                    cwd=work, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, 1)
            self.assertIn('sample.py:1', result.stderr)
            self.assertNotIn(value, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
