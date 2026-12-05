import copy
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_auto_discoveries_forgejo import FakeForgejoAPI
from test_auto_discoveries_onboarding import FakeDestinationAPI, FakeSourceAPI, FakeStore, _http_error
from test_recreate_parity import (
    _dest_repo_fj,
    _dest_repo_gh,
    _make_config,
    _run_forgejo_entry,
    _run_github_entry,
)
from test_reconcile_assets import Destination, SOURCE, Source
from test_source_recreate_recovery import _init_bare_with_commits

from repo_mirror import forgejo_dispatch, forgejo_sync
from repo_mirror.auto_discoveries_onboarding import GitHubDestinationOnboardingAdapter, onboard_auto_discoveries
from repo_mirror.forgejo_automatic_transition import prepare_source_transition
from repo_mirror.journal import FailureJournal
from repo_mirror.logging_utils import SAFE_ERROR_MESSAGES, error_detail
from repo_mirror.migration_attestation import sign
from repo_mirror.migrations import _destination_mirror, blob_sha, plan_migration, rewrite_config
from repo_mirror.repository import mirror_releases
from repo_mirror.sources import source_marker


MULTI_COPY_TRANSITION_MESSAGE = 'multi-copy destination does not support source-identity transitions'


class MirrorCopiesBlockerTests(unittest.TestCase):
    # Blocker 1: forgejo_automatic_transition.prepare_source_transition
    def test_prepare_source_transition_relocates_single_after_multi_and_refuses_multi(self):
        secret = 's' * 32
        config = {
            'destinations': {'home': {}},
            'repositories': [
                {
                    'source': {'url': 'https://github.com/alice/multi', 'id': 10},
                    'mirrors': {
                        'home': [
                            {'name': 'multi-a', 'id': 101},
                            {'name': 'multi-b', 'id': 102},
                        ]
                    },
                },
                {
                    'source': {'url': 'https://github.com/bob/single', 'id': 20},
                    'mirrors': {'home': {'name': 'single', 'id': 201}},
                },
            ],
        }
        before = copy.deepcopy(config)

        # Relocating bob/single (parsed entry index 2, raw index 1) succeeds and leaves alice/multi untouched.
        moved_bob = prepare_source_transition(
            config,
            2,
            {
                'id': 20,
                'full_name': 'bob/renamed',
                'html_url': 'https://github.com/bob/renamed',
                'clone_url': 'https://github.com/bob/renamed.git',
            },
            3300,
            'dest',
            secret,
        )
        self.assertEqual(moved_bob['repositories'][0], before['repositories'][0])
        self.assertEqual(moved_bob['repositories'][1]['source']['url'], 'https://github.com/bob/renamed')
        self.assertEqual(moved_bob['repositories'][1]['mirrors']['home']['name'], 'renamed')
        self.assertEqual(moved_bob['repositories'][1]['mirrors']['home']['legacy']['url'], 'https://github.com/bob/single')

        # Relocating alice/multi (parsed index 0 or 1) refuses cleanly with the fixed message and changes nothing.
        for idx in (0, 1):
            with self.assertRaisesRegex(ValueError, MULTI_COPY_TRANSITION_MESSAGE):
                prepare_source_transition(
                    config,
                    idx,
                    {'id': 10, 'full_name': 'alice/moved', 'html_url': 'https://github.com/alice/moved'},
                    3300,
                    'dest',
                    secret,
                )
        self.assertEqual(config, before)

    # Blocker 2: source_recreate_recovery.recover_recreated_sources (both shapes, both entry points)
    def test_recreate_recovery_github_and_forgejo_entry_points_single_list_and_multi_copy(self):
        for runner in ('github', 'forgejo'):
            with self.subTest(runner=runner), tempfile.TemporaryDirectory() as tmp:
                profile = 'main' if runner == 'github' else 'forgejo-local'
                old_bare = _init_bare_with_commits(tmp, f'{runner}-old', ['init'])
                new_bare = _init_bare_with_commits(tmp, f'{runner}-new', ['recreated'], base_repo=old_bare)

                multi_entry = {
                    'source': {'url': 'https://github.com/alice/multi', 'id': 101},
                    'mirrors': {
                        profile: [
                            {'name': 'multi-a', 'id': 5001},
                            {'name': 'multi-b', 'id': 5002},
                        ]
                    },
                }
                single_list_entry = {
                    'source': {'url': 'https://github.com/bob/single', 'id': 202},
                    'mirrors': {profile: [{'name': 'single-copy', 'id': 6001}]},
                }
                doc = _make_config(runner, [multi_entry, single_list_entry])

                src_api = FakeSourceAPI(
                    routes={
                        'https://api.github.com/repos/alice/multi': {
                            'id': 111,
                            'name': 'multi',
                            'full_name': 'alice/multi',
                            'clone_url': 'https://github.com/alice/multi.git',
                            'default_branch': 'main',
                        },
                        'https://api.github.com/repos/bob/single': {
                            'id': 222,
                            'name': 'single',
                            'full_name': 'bob/single',
                            'clone_url': 'https://github.com/bob/single.git',
                            'default_branch': 'main',
                        },
                        'https://api.github.com/repositories/101': _http_error(
                            'https://api.github.com/repositories/101', 404
                        ),
                        'https://api.github.com/repositories/202': _http_error(
                            'https://api.github.com/repositories/202', 404
                        ),
                    },
                )
                marker_multi_a = source_marker({'type': 'github', 'base_url': 'https://github.com', 'owner': 'alice'}, 'multi')
                marker_bob = source_marker({'type': 'github', 'base_url': 'https://github.com', 'owner': 'bob'}, 'single')
                lineage_urls = {
                    'https://github.com/alice/multi.git': new_bare,
                    'https://github.com/bob/single.git': new_bare,
                    'https://github.com/dest/single-copy.git': old_bare,
                    'http://127.0.0.1:3000/dest/single-copy.git': old_bare,
                }

                if runner == 'github':
                    dst_api = FakeDestinationAPI(
                        existing={
                            'multi-a': _dest_repo_gh('multi-a', 5001, marker_multi_a),
                            'multi-b': _dest_repo_gh('multi-b', 5002, marker_multi_a),
                            'single-copy': _dest_repo_gh('single-copy', 6001, marker_bob),
                        },
                    )
                    res = _run_github_entry(doc, src_api, dst_api, lineage_urls=lineage_urls)
                else:
                    fj_api = FakeForgejoAPI(
                        owner='dest',
                        existing={
                            'multi-a': _dest_repo_fj('multi-a', 5001, 'repo-mirror-source: github.com/alice/multi'),
                            'multi-b': _dest_repo_fj('multi-b', 5002, 'repo-mirror-source: github.com/alice/multi'),
                            'single-copy': _dest_repo_fj('single-copy', 6001, 'repo-mirror-source: github.com/bob/single'),
                        },
                        control_repo='dest/control',
                    )
                    res = _run_forgejo_entry(doc, src_api, fj_api, lineage_urls=lineage_urls)

                self.assertEqual(res['exit_code'], 1)
                self.assertIn(MULTI_COPY_TRANSITION_MESSAGE, res['output'])
                # Multi-copy entry is untouched; single-copy 1-element list entry is recovered and stays a 1-element list.
                self.assertEqual(res['final_doc']['repositories'][0], multi_entry)
                self.assertEqual(res['final_doc']['repositories'][1]['source']['id'], 222)
                self.assertIsInstance(res['final_doc']['repositories'][1]['mirrors'][profile], list)
                self.assertEqual(len(res['final_doc']['repositories'][1]['mirrors'][profile]), 1)
                self.assertNotEqual(res['final_doc']['repositories'][1]['mirrors'][profile][0]['id'], 6001)

    # Blocker 3: migrations.py
    def test_migrations_locates_single_list_preserves_shape_and_refuses_multi_copy(self):
        secret = 's' * 32
        single_list_doc = {
            'destinations': {'main': {'account_type': 'personal'}},
            'repositories': [
                {
                    'source': {'url': 'https://github.com/bob/old', 'id': 20},
                    'mirrors': {'main': [{'name': 'old-copy', 'id': 201}]},
                }
            ],
        }
        profile, mirror, _ = _destination_mirror(single_list_doc, 201)
        self.assertEqual(profile, 'main')
        self.assertEqual(mirror['name'], 'old-copy')

        raw = (json.dumps(single_list_doc, indent=2) + '\n').encode('utf-8')
        entry = plan_migration(
            {
                'source_origin': 'https://api.github.com',
                'source_id': 20,
                'original_owner': 'bob',
                'original_name': 'old',
                'owner': 'bob',
                'name': 'new',
                'destination': {'profile': 'main', 'owner': 'dest', 'name': 'old-copy', 'id': 201},
            },
            {'document': copy.deepcopy(single_list_doc), 'path': 'config.json', 'base_sha': blob_sha(raw)},
            secret=secret,
        )
        rewritten = json.loads(rewrite_config(raw, entry).decode('utf-8'))
        self.assertIsInstance(rewritten['repositories'][0]['mirrors']['main'], list)
        self.assertEqual(len(rewritten['repositories'][0]['mirrors']['main']), 1)
        self.assertEqual(rewritten['repositories'][0]['mirrors']['main'][0]['id'], 201)
        self.assertEqual(rewritten['repositories'][0]['source']['url'], 'https://github.com/bob/new')

        multi_doc = {
            'destinations': {'main': {'account_type': 'personal'}},
            'repositories': [
                {
                    'source': {'url': 'https://github.com/alice/multi', 'id': 10},
                    'mirrors': {
                        'main': [
                            {'name': 'multi-a', 'id': 101},
                            {'name': 'multi-b', 'id': 102},
                        ]
                    },
                }
            ],
        }
        multi_raw = (json.dumps(multi_doc, indent=2) + '\n').encode('utf-8')
        with self.assertRaisesRegex(ValueError, MULTI_COPY_TRANSITION_MESSAGE):
            _destination_mirror(multi_doc, 101)
        with self.assertRaisesRegex(ValueError, MULTI_COPY_TRANSITION_MESSAGE):
            plan_migration(
                {
                    'source_origin': 'https://api.github.com',
                    'source_id': 10,
                    'original_owner': 'alice',
                    'original_name': 'multi',
                    'owner': 'alice',
                    'name': 'multi-new',
                    'destination': {'profile': 'main', 'owner': 'dest', 'name': 'multi-a', 'id': 101},
                },
                {'document': copy.deepcopy(multi_doc), 'path': 'config.json', 'base_sha': blob_sha(multi_raw)},
                secret=secret,
            )
        multi_entry = copy.deepcopy(entry)
        multi_entry['destination']['id'] = 101
        multi_entry['destination']['name'] = 'multi-a'
        with self.assertRaisesRegex(ValueError, MULTI_COPY_TRANSITION_MESSAGE):
            rewrite_config(multi_raw, multi_entry)

    # Blocker 4: Failure-journal identity
    @patch.dict('os.environ', {'MIRROR_TIMESTAMP_SECRET': 'fixture-signing-secret-0123456789abcdef'})
    def test_failure_journal_keys_and_forgejo_files_isolate_unpinned_copies(self):
        src_a = {**SOURCE, 'mirror': {'name': 'copy-a'}}
        src_b = {**SOURCE, 'mirror': {'name': 'copy-b'}}
        self.assertNotEqual(
            FailureJournal.key(src_a, 'demo', 'dest', 'v1', 'asset.bin'),
            FailureJournal.key(src_b, 'demo', 'dest', 'v1', 'asset.bin'),
        )

        # Failing on copy-a is NOT cleared when copy-b succeeds.
        with tempfile.TemporaryDirectory() as directory:
            journal = FailureJournal(Path(directory) / 'journal.json')
            with self.assertRaisesRegex(RuntimeError, 'release asset uploads failed'):
                mirror_releases(
                    src_a,
                    'demo',
                    'dest',
                    Source(),
                    Destination(),
                    'https://api.github.com/repos/alice/demo',
                    'https://api.github.com/repos/dest/copy-a',
                    source_marker(src_a, 'demo'),
                    initializing=False,
                    journal=journal,
                )
            failed_a = FailureJournal.key(src_a, 'demo', 'dest', 'v1', 'changed', destination_name='copy-a')
            self.assertIn(failed_a, journal.failures)

            dst_ok = Destination()
            dst_ok.fail = False
            mirror_releases(
                src_b,
                'demo',
                'dest',
                Source(),
                dst_ok,
                'https://api.github.com/repos/alice/demo',
                'https://api.github.com/repos/dest/copy-b',
                source_marker(src_b, 'demo'),
                initializing=False,
                journal=journal,
            )
            self.assertIn(failed_a, journal.failures)

        # On Forgejo, two unpinned copies use different journal files.
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(port=3300, owner='local')
            dest = SimpleNamespace(begin_initialization=lambda *a: False, run_pin=None)
            mappings = {
                'alice/demo': None,
            }
            created_journals = []

            class RecordingJournal(FailureJournal):
                def __init__(self, path):
                    created_journals.append(os.path.basename(path))
                    super().__init__(path)

            entry_a = {'url': 'https://github.com/alice/demo', 'identity': 'alice/demo', 'destination_name': 'copy-a'}
            entry_b = {'url': 'https://github.com/alice/demo', 'identity': 'alice/demo', 'destination_name': 'copy-b'}
            for entry in (entry_a, entry_b):
                with (
                    patch.object(forgejo_sync, 'FailureJournal', RecordingJournal),
                    patch.object(forgejo_sync, 'ForgejoSourceAdapter', return_value=SimpleNamespace(pages=lambda *a: [], request=Mock())),
                    patch.object(forgejo_sync, 'sync_refs', return_value=0),
                    patch.object(forgejo_sync, 'snapshot_refs', return_value=(None, {}, {})),
                    patch.object(forgejo_sync, 'ForgejoDestinationAdapter', return_value=Mock(target='target')),
                    patch.object(forgejo_sync, 'mirror_releases'),
                ):
                    forgejo_sync._sync_requested(
                        args,
                        ['alice/demo'],
                        dest,
                        'token',
                        'local',
                        'secret',
                        tmp,
                        mappings={'alice/demo': entry},
                        multi_copy=True,
                    )
            self.assertEqual(len(created_journals), 2)
            self.assertNotEqual(created_journals[0], created_journals[1])

    # Blocker 5: Safe error messages
    def test_new_multi_copy_messages_survive_error_detail(self):
        for msg in ('cannot rename multi-copy destination', MULTI_COPY_TRANSITION_MESSAGE):
            self.assertIn(msg, SAFE_ERROR_MESSAGES)
            self.assertEqual(error_detail(ValueError(msg)), msg)
            prefixed = f"authentication 'mirrorbot': {msg}"
            self.assertEqual(error_detail(ValueError(prefixed)), prefixed)

    # Blocker 6: auto_discoveries_onboarding._plan_rule
    def test_auto_discoveries_onboarding_adopts_single_list_and_refuses_multi_copy(self):
        from repo_mirror.auto_discoveries_onboarding import _plan_rule
        from repo_mirror.config_named import _normalize_auto_discoveries

        rule_url = 'https://github.com/acme'
        config = {
            'graphql': False,
            'destinations': {'main': {'account_type': 'personal'}},
            'auto_discoveries': [{'type': 'github', 'url': rule_url}],
            'repositories': [
                {
                    'source': {'url': 'https://github.com/acme/single', 'id': 10},
                    'mirrors': {'main': [{'id': 1001}]},
                    'discovered_by': rule_url,
                },
            ],
        }
        raw = (json.dumps(config, indent=2) + '\n').encode('utf-8')
        store = FakeStore(raw)
        src_api = FakeSourceAPI(
            routes={
                'https://api.github.com/users/acme': {'id': 1, 'login': 'acme', 'type': 'Organization'},
                'https://api.github.com/repos/acme/single': {
                    'id': 11,
                    'name': 'single',
                    'full_name': 'acme/single',
                    'private': False,
                    'clone_url': 'https://github.com/acme/single.git',
                },
                'https://api.github.com/repos/acme/multi': {
                    'id': 21,
                    'name': 'multi',
                    'full_name': 'acme/multi',
                    'private': False,
                    'clone_url': 'https://github.com/acme/multi.git',
                },
                'https://api.github.com/repositories/10': _http_error('https://api.github.com/repositories/10', 404),
                'https://api.github.com/repositories/20': _http_error('https://api.github.com/repositories/20', 404),
            },
            pages_routes={
                'https://api.github.com/orgs/acme/repos?type=all': [
                    {
                        'id': 11,
                        'name': 'single',
                        'full_name': 'acme/single',
                        'private': False,
                        'clone_url': 'https://github.com/acme/single.git',
                    },
                ],
            },
        )
        marker_single = source_marker({'type': 'github', 'base_url': 'https://github.com', 'owner': 'acme'}, 'single')
        dst_api = FakeDestinationAPI(
            existing={'mirror-acme-single': _dest_repo_gh('mirror-acme-single', 1001, marker_single)},
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            res = onboard_auto_discoveries(
                raw,
                store,
                lambda _stub: src_api,
                dst_api,
                owner='dest',
                account_type='personal',
                selected_destination='main',
            )
        published = json.loads(res.config_bytes.decode('utf-8'))
        self.assertEqual(published['repositories'][0]['source']['id'], 11)
        self.assertEqual(res.conflicts, ())

        # Direct _plan_rule check for a 2-copy discovered_by entry: refuses cleanly without AttributeError.
        raw_rule = {'type': 'github', 'url': rule_url}
        rule = _normalize_auto_discoveries([raw_rule])[0]
        multi_repos = [
            {
                'source': {'url': 'https://github.com/acme/multi', 'id': 20},
                'mirrors': {
                    'main': [
                        {'name': 'mirror-acme-multi-a', 'id': 2001},
                        {'name': 'mirror-acme-multi-b', 'id': 2002},
                    ]
                },
                'discovered_by': rule_url,
            }
        ]
        src_api_multi = FakeSourceAPI(
            routes={
                'https://api.github.com/users/acme': {'id': 1, 'login': 'acme', 'type': 'Organization'},
                'https://api.github.com/repositories/20': _http_error('https://api.github.com/repositories/20', 404),
            },
            pages_routes={
                'https://api.github.com/orgs/acme/repos?type=all': [
                    {
                        'id': 21,
                        'name': 'multi',
                        'full_name': 'acme/multi',
                        'private': False,
                        'clone_url': 'https://github.com/acme/multi.git',
                    },
                ],
            },
        )
        plan = _plan_rule(
            0,
            1,
            rule,
            raw_rule,
            'main',
            multi_repos,
            src_api_multi,
        )
        self.assertEqual(len(plan.conflicts), 1)
        self.assertEqual(plan.conflicts[0].reason, MULTI_COPY_TRANSITION_MESSAGE)

    # Blocker 7: forgejo_dispatch.plan_dispatch
    def test_forgejo_dispatch_publishes_single_list_as_object(self):
        document = {
            'authentications': {
                'forgejo-local': {'type': 'forgejo-token', 'token': {'from_env': 'FORGEJO_TOKEN'}},
            },
            'destinations': {
                'home': {'type': 'forgejo', 'url': 'http://127.0.0.1:3000', 'owner': 'local', 'auth': 'forgejo-local'}
            },
            'repositories': [
                {
                    'source': {'url': 'https://github.com/Owner/Alpha', 'id': 10},
                    'mirrors': {'home': [{'name': 'custom', 'id': 20, 'ignore_releases': True}]},
                }
            ],
        }
        published, runtime, selected = forgejo_dispatch.plan_dispatch(
            document,
            {'source_urls': 'https://github.com/Owner/Alpha', 'add_to_config': 'true', 'ignore_releases': 'false'},
            owner='local',
            port=3000,
            source_lookup=lambda _u, _k: 10,
            prepare_destination=lambda _s, m, *, create: m.get('id'),
        )
        self.assertEqual(selected, ['https://github.com/Owner/Alpha'])
        self.assertIsNotNone(published)
        self.assertEqual(published['repositories'][0]['mirrors']['home'], {'name': 'custom', 'id': 20})
        self.assertEqual(runtime['repositories'][0]['mirrors']['home'], {'name': 'custom', 'id': 20})
