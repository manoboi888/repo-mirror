import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from repo_mirror import forgejo_sync
from repo_mirror.journal import FailureJournal
from repo_mirror.repository import mirror_releases
from repo_mirror.sources import source_marker

SOURCE = {'type': 'github', 'base_url': 'https://github.com', 'owner': 'alice'}


class _TwoReleaseSource:
    def request(self, *args):
        if args[1].endswith('/releases/latest'):
            raise __import__('urllib.error', fromlist=['HTTPError']).HTTPError(args[1], 404, '', {}, None)
        if '/releases/' in args[1] and args[1].rsplit('/', 1)[-1].isdigit():
            return next(
                r.copy()
                for r in self.pages(args[1].rsplit('/', 1)[0])
                if str(r.get('id')) == args[1].rsplit('/', 1)[-1]
            )
        return {'clone_url': 'https://github.com/alice/demo.git'}

    def pages(self, url):
        if url.endswith('/releases'):
            return [
                {'id': 2, 'tag_name': 'v2', 'name': 'v2', 'body': 'notes2'},
                {'id': 1, 'tag_name': 'v1', 'name': 'v1', 'body': 'notes1'},
            ]
        if url.endswith('/releases/1/assets'):
            return [
                {'name': 'changed', 'size': 3, 'browser_download_url': 'https://github.com/changed'},
            ]
        return []

    def download(self, url, out):
        out.write(b'new')


class _TwoReleaseDestination:
    def __init__(self, marker, *, fail):
        self.fail = fail
        self.retried_tags = []
        self.deleted = []
        self.assets = {'changed': b'old'}
        self.releases = [
            {
                'id': 20,
                'tag_name': 'v2',
                'name': 'v2',
                'body': f'notes2\n\n{marker}',
                'draft': False,
                'prerelease': False,
                'upload_url': 'https://uploads.github.com/20{?name}',
            },
            {
                'id': 10,
                'tag_name': 'v1',
                'name': 'v1',
                'body': f'notes1\n\n{marker}',
                'draft': False,
                'prerelease': False,
                'upload_url': 'https://uploads.github.com/10{?name}',
            },
        ]

    def request(self, method, url, data=None):
        if '/releases/tags/' in url:
            tag = url.rsplit('/', 1)[-1]
            return next(r.copy() for r in self.releases if r['tag_name'] == tag)
        if method == 'PATCH' and url.endswith('/releases/10'):
            self.releases[1].update(data)
            return self.releases[1].copy()
        if method == 'DELETE':
            self.deleted.append(url)
            self.assets.pop('changed', None)
        return {}

    def pages(self, url):
        if url.endswith('/releases'):
            return [r.copy() for r in self.releases]
        if url.endswith('/releases/10/assets'):
            return [
                {
                    'id': i,
                    'name': n,
                    'size': len(b),
                    'state': 'uploaded',
                    'url': 'https://api.github.com/assets/' + n,
                }
                for i, (n, b) in enumerate(self.assets.items(), 1)
            ]
        return []

    def download(self, url, out):
        out.write(self.assets[url.rsplit('/', 1)[-1]])

    def upload(self, url, data, content_type):
        self.retried_tags.append(url)
        if self.fail:
            raise RuntimeError('interrupted')
        self.assets[url.split('name=')[1]] = data.read()


class MirrorCopiesJournalContinuityTests(unittest.TestCase):
    # Blocker 1: Forgejo single-copy journal continuity, pinning invariance, and multi-copy separation
    @patch.dict('os.environ', {'MIRROR_TIMESTAMP_SECRET': 'fixture-signing-secret-0123456789abcdef', 'GITHUB_TOKEN': 'gh-tok'})
    def test_forgejo_single_copy_journal_continuity_and_pinning(self):
        secret = 'fixture-signing-secret-0123456789abcdef'
        identity = 'alice/demo'
        expected_filename = hashlib.sha256(f'3300:local:{identity}'.encode()).hexdigest() + '.json'

        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            journal_dir = os.path.join(tmp, 'journals')
            os.makedirs(journal_dir, mode=0o700)
            secret_file = os.path.join(tmp, 'secret')
            token_file = os.path.join(tmp, 'token')
            config_file = os.path.join(tmp, 'config.json')
            for path, content in ((secret_file, secret), (token_file, 'local-token')):
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(content)
                os.chmod(path, 0o600)

            legacy_path = os.path.join(journal_dir, expected_filename)
            journal = FailureJournal(legacy_path)
            unscoped_key = FailureJournal.key(SOURCE, 'demo', 'local', 'v1', 'changed')
            journal.set(unscoped_key, True)
            journal.intent_store(secret, 'migration-1').begin({'source_id': 11, 'destination_id': 22})

            pinned_config = {
                'destinations': {'local': {}},
                'repositories': [
                    {
                        'source': {'url': 'https://github.com/alice/demo', 'id': 11},
                        'mirrors': {'local': {'name': 'custom-copy', 'id': 22}},
                    }
                ],
            }
            with open(config_file, 'w', encoding='utf-8') as f:
                json.dump(pinned_config, f)

            marker = source_marker(SOURCE, 'demo')
            src_adapter = _TwoReleaseSource()
            src_adapter.base = 'https://api.github.com/repos/alice/demo'
            dst_adapter = _TwoReleaseDestination(marker, fail=False)
            dst_adapter.target = 'http://127.0.0.1:3300/api/v1/repos/local/custom-copy'
            repo_meta = {
                'id': 11,
                'full_name': 'alice/demo',
                'clone_url': 'https://github.com/alice/demo.git',
            }

            class _ForgejoTestSource(_TwoReleaseSource):
                def request(self, *args):
                    if args[1] == 'https://api.github.com/repos/alice/demo':
                        return repo_meta
                    return super().request(*args)

            src_api = _ForgejoTestSource()

            opened = []

            class RecordingJournal(FailureJournal):
                def __init__(self, path):
                    opened.append(os.path.basename(path))
                    super().__init__(path)

            dest = SimpleNamespace(
                begin_initialization=lambda *a, **kw: False,
                revalidate=lambda *a, **kw: None,
                run_pin=(22, marker),
            )
            with (
                patch.object(forgejo_sync, 'FailureJournal', RecordingJournal),
                patch.object(forgejo_sync, 'ForgejoDestination', return_value=dest),
                patch.object(forgejo_sync, 'source_pipeline', return_value=(SOURCE, 'tok', src_api, 'demo')),
                patch.object(forgejo_sync, 'ForgejoSourceAdapter', return_value=src_adapter),
                patch.object(forgejo_sync, 'ForgejoDestinationAdapter', return_value=dst_adapter),
                patch.object(forgejo_sync, 'validate_source_release_listing'),
                patch.object(forgejo_sync, 'validate_source_latest'),
                patch.object(forgejo_sync, 'fetch_source_latest', return_value=None),
                patch.object(forgejo_sync, 'sync_refs', return_value=0),
                patch.object(forgejo_sync, 'snapshot_refs', return_value=(None, {}, {})),
                patch.object(forgejo_sync, 'destination_locks'),
            ):
                code = forgejo_sync.main([
                    '--config', config_file,
                    '--port', '3300',
                    '--owner', 'local',
                    '--token-file', token_file,
                    '--timestamp-secret-file', secret_file,
                    '--use-github-token',
                    '--journal-dir', journal_dir,
                    '--source', 'https://github.com/alice/demo',
                ])

            self.assertEqual(code, 0)
            self.assertEqual(opened, [expected_filename])
            self.assertTrue(dst_adapter.retried_tags)
            reloaded = FailureJournal(legacy_path)
            self.assertEqual(reloaded.failures, set())
            self.assertEqual(
                reloaded.intent_store(secret, 'migration-1').load(),
                {'binding': {'source_id': 11, 'destination_id': 22}, 'phase': 'prepared'},
            )

            # Unpinned single-copy uses the exact same filename as pinned single-copy.
            opened.clear()
            unpinned_config = {
                'destinations': {'local': {}},
                'repositories': [
                    {
                        'source': {'url': 'https://github.com/alice/demo'},
                        'mirrors': {'local': [{'name': 'custom-copy'}]},
                    }
                ],
            }
            with open(config_file, 'w', encoding='utf-8') as f:
                json.dump(unpinned_config, f)
            with (
                patch.object(forgejo_sync, 'FailureJournal', RecordingJournal),
                patch.object(forgejo_sync, 'ForgejoDestination', return_value=SimpleNamespace(begin_initialization=lambda *a, **kw: False, revalidate=lambda *a, **kw: None, run_pin=None)),
                patch.object(forgejo_sync, 'source_pipeline', return_value=(SOURCE, 'tok', src_api, 'demo')),
                patch.object(forgejo_sync, 'ForgejoSourceAdapter', return_value=src_adapter),
                patch.object(forgejo_sync, 'ForgejoDestinationAdapter', return_value=dst_adapter),
                patch.object(forgejo_sync, 'validate_source_release_listing'),
                patch.object(forgejo_sync, 'validate_source_latest'),
                patch.object(forgejo_sync, 'fetch_source_latest', return_value=None),
                patch.object(forgejo_sync, 'sync_refs', return_value=0),
                patch.object(forgejo_sync, 'snapshot_refs', return_value=(None, {}, {})),
                patch.object(forgejo_sync, 'destination_locks'),
            ):
                code = forgejo_sync.main([
                    '--config', config_file,
                    '--port', '3300',
                    '--owner', 'local',
                    '--token-file', token_file,
                    '--timestamp-secret-file', secret_file,
                    '--use-github-token',
                    '--journal-dir', journal_dir,
                    '--source', 'https://github.com/alice/demo',
                ])
            self.assertEqual(code, 0)
            self.assertEqual(opened, [expected_filename])

    @patch.dict('os.environ', {'GITHUB_TOKEN': 'gh-tok'})
    def test_forgejo_multi_copy_distinct_files_and_legacy_destination_name(self):
        secret = 'fixture-signing-secret-0123456789abcdef'
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            journal_dir = os.path.join(tmp, 'journals')
            os.makedirs(journal_dir, mode=0o700)
            secret_file = os.path.join(tmp, 'secret')
            token_file = os.path.join(tmp, 'token')
            config_file = os.path.join(tmp, 'config.json')
            for path, content in ((secret_file, secret), (token_file, 'local-token')):
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(content)
                os.chmod(path, 0o600)

            multi_config = {
                'destinations': {'local': {}},
                'repositories': [
                    {
                        'source': {'url': 'https://github.com/alice/demo'},
                        'mirrors': {'local': [{'name': 'copy-a'}, {'name': 'copy-b'}]},
                    }
                ],
            }
            with open(config_file, 'w', encoding='utf-8') as f:
                json.dump(multi_config, f)

            opened = []

            class RecordingJournal(FailureJournal):
                def __init__(self, path):
                    opened.append(os.path.basename(path))
                    super().__init__(path)

            dest = SimpleNamespace(begin_initialization=lambda *a, **kw: False, revalidate=lambda *a, **kw: None, run_pin=None)
            with (
                patch.object(forgejo_sync, 'FailureJournal', RecordingJournal),
                patch.object(forgejo_sync, 'ForgejoDestination', return_value=dest),
                patch.object(forgejo_sync, 'source_pipeline', return_value=(SOURCE, 'tok', SimpleNamespace(pages=lambda *a: [], request=Mock()), 'demo')),
                patch.object(forgejo_sync, 'ForgejoSourceAdapter', return_value=SimpleNamespace(pages=lambda *a: [], request=Mock())),
                patch.object(forgejo_sync, 'ForgejoDestinationAdapter', return_value=Mock(target='target')),
                patch.object(forgejo_sync, 'validate_source_release_listing'),
                patch.object(forgejo_sync, 'validate_source_latest'),
                patch.object(forgejo_sync, 'fetch_source_latest', return_value=None),
                patch.object(forgejo_sync, 'sync_refs', return_value=0),
                patch.object(forgejo_sync, 'snapshot_refs', return_value=(None, {}, {})),
                patch.object(forgejo_sync, 'mirror_releases'),
                patch.object(forgejo_sync, 'destination_locks'),
            ):
                code = forgejo_sync.main([
                    '--config', config_file,
                    '--port', '3300',
                    '--owner', 'local',
                    '--token-file', token_file,
                    '--timestamp-secret-file', secret_file,
                    '--use-github-token',
                    '--journal-dir', journal_dir,
                    '--source', 'https://github.com/alice/demo',
                ])

            self.assertEqual(code, 0)
            self.assertEqual(len(opened), 2)
            self.assertNotEqual(opened[0], opened[1])
            self.assertEqual(
                opened,
                [
                    hashlib.sha256(b'3300:local:alice/demo:copy-a').hexdigest() + '.json',
                    hashlib.sha256(b'3300:local:alice/demo:copy-b').hexdigest() + '.json',
                ],
            )

            # Route carrying legacy_destination_name uses it for the name component.
            opened.clear()
            entry_relocated = {
                'url': 'https://github.com/alice/demo',
                'identity': 'alice/demo',
                'destination_name': 'new-copy',
                'legacy_destination_name': 'old-copy',
                'legacy_url': 'https://github.com/alice/demo',
                'legacy_identity': 'alice/demo',
                'source_id': 11,
                'destination_id': 22,
                'signature': '0' * 64,
            }
            with (
                patch.object(forgejo_sync, 'FailureJournal', RecordingJournal),
                patch('repo_mirror.migration_attestation.verify'),
                patch.object(forgejo_sync, 'source_pipeline', return_value=(SOURCE, 'tok', SimpleNamespace(pages=lambda *a: [], request=Mock(return_value={'id': 11, 'full_name': 'alice/demo', 'clone_url': 'https://github.com/alice/demo.git'})), 'demo')),
                patch.object(forgejo_sync, 'ForgejoSourceAdapter', return_value=SimpleNamespace(pages=lambda *a: [], request=Mock())),
                patch.object(forgejo_sync, 'ForgejoDestinationAdapter', return_value=Mock(target='target')),
                patch.object(forgejo_sync, 'validate_source_release_listing'),
                patch.object(forgejo_sync, 'validate_source_latest'),
                patch.object(forgejo_sync, 'fetch_source_latest', return_value=None),
                patch.object(forgejo_sync, 'sync_refs', return_value=0),
                patch.object(forgejo_sync, 'snapshot_refs', return_value=(None, {}, {})),
                patch.object(forgejo_sync, 'mirror_releases'),
            ):
                code = forgejo_sync._sync_requested(
                    SimpleNamespace(port=3300, owner='local'),
                    ['alice/demo'],
                    dest,
                    'tok',
                    'local',
                    secret,
                    journal_dir,
                    mappings={'alice/demo': entry_relocated},
                    multi_copy=True,
                )
            self.assertEqual(code, 0)
            self.assertEqual(
                opened,
                [hashlib.sha256(b'3300:local:alice/demo:old-copy:22').hexdigest() + '.json'],
            )

    # Blocker 2: GitHub legacy failure keys migrate and clear/persist for single-copy repositories
    @patch.dict('os.environ', {'MIRROR_TIMESTAMP_SECRET': 'fixture-signing-secret-0123456789abcdef'})
    def test_github_legacy_failure_key_succeeding_release(self):
        src_cfg = {**SOURCE, 'mirror': {'name': 'custom-dest', 'destination_id': 42}}
        unscoped_key = FailureJournal.key(SOURCE, 'demo', 'dest', 'v1', 'changed')
        scoped_key = FailureJournal.key(src_cfg, 'demo', 'dest', 'v1', 'changed')
        self.assertNotEqual(unscoped_key, scoped_key)

        with tempfile.TemporaryDirectory() as directory:
            journal = FailureJournal(Path(directory) / 'journal.json')
            journal.set(unscoped_key, True)
            marker = source_marker(src_cfg, 'demo')
            dst = _TwoReleaseDestination(marker, fail=False)
            mirror_releases(
                src_cfg,
                'demo',
                'dest',
                _TwoReleaseSource(),
                dst,
                'https://api.github.com/repos/alice/demo',
                'https://api.github.com/repos/dest/custom-dest',
                marker,
                initializing=False,
                journal=journal,
            )
            self.assertTrue(dst.retried_tags)
            self.assertNotIn(unscoped_key, journal.failures)
            self.assertNotIn(scoped_key, journal.failures)

    @patch.dict('os.environ', {'MIRROR_TIMESTAMP_SECRET': 'fixture-signing-secret-0123456789abcdef'})
    def test_github_legacy_failure_key_failing_release(self):
        src_cfg = {**SOURCE, 'mirror': {'name': 'custom-dest', 'destination_id': 42}}
        unscoped_key = FailureJournal.key(SOURCE, 'demo', 'dest', 'v1', 'changed')
        scoped_key = FailureJournal.key(src_cfg, 'demo', 'dest', 'v1', 'changed')
        self.assertNotEqual(unscoped_key, scoped_key)

        with tempfile.TemporaryDirectory() as directory:
            journal = FailureJournal(Path(directory) / 'journal.json')
            journal.set(unscoped_key, True)
            marker = source_marker(src_cfg, 'demo')
            dst = _TwoReleaseDestination(marker, fail=True)
            with self.assertRaisesRegex(RuntimeError, 'release asset uploads failed'):
                mirror_releases(
                    src_cfg,
                    'demo',
                    'dest',
                    _TwoReleaseSource(),
                    dst,
                    'https://api.github.com/repos/alice/demo',
                    'https://api.github.com/repos/dest/custom-dest',
                    marker,
                    initializing=False,
                    journal=journal,
                )
            self.assertTrue(dst.retried_tags)
            self.assertNotIn(unscoped_key, journal.failures)
            self.assertIn(scoped_key, journal.failures)


if __name__ == '__main__':
    unittest.main()
