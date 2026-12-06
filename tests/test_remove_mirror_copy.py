"""Parity tests for removing a single mirror copy across GitHub and Forgejo runners."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from repo_mirror import adhoc, forgejo_dispatch, forgejo_dispatch_runtime
from repo_mirror.logging_utils import SAFE_ERROR_MESSAGES, error_detail

SOURCE_URL = 'https://github.com/acme/alpha'
OTHER_URL = 'https://github.com/acme/beta'


def _base_config(copies, *, extra_destinations=None, other_repo=False):
    destinations = {'main': {'account_type': 'personal'}}
    if extra_destinations:
        destinations.update(extra_destinations)
    mirrors = {'main': copy.deepcopy(copies)}
    if extra_destinations:
        for name in extra_destinations:
            mirrors[name] = {'name': f'{name}-alpha', 'id': 900}
    repositories = [{'source': {'url': SOURCE_URL, 'id': 10}, 'mirrors': mirrors}]
    if other_repo:
        repositories.append({'source': {'url': OTHER_URL, 'id': 20}, 'mirrors': {'main': {'name': 'beta-copy', 'id': 200}}})
    result = {'graphql': False, 'destinations': destinations, 'repositories': repositories}
    if extra_destinations:
        result['default_destination'] = 'main'
    return result


def _run_github(document, *, source_urls=SOURCE_URL, destination_name='', destination_profile=None):
    cfg = copy.deepcopy(document)
    changed = adhoc.remove_from_config(
        cfg,
        source_urls,
        destination=destination_name,
        destination_profile=destination_profile,
    )
    return cfg if changed else None


def _run_forgejo(document, *, source_urls=SOURCE_URL, destination_name='', destination_profile=None):
    inputs = {
        'source_urls': source_urls,
        'remove_from_config': True,
        'destination_name': destination_name,
    }
    if destination_profile is not None:
        inputs['destination'] = destination_profile
    published, _runtime, selected = forgejo_dispatch.plan_dispatch(
        copy.deepcopy(document),
        inputs,
        owner='local',
        port=3000,
        source_lookup=Mock(),
        prepare_destination=Mock(),
    )
    assert selected == []
    return published


class RemoveMirrorCopyParityTests(unittest.TestCase):
    def test_parity_table_single_copy_removal(self):
        three_copies = [
            {'name': 'copy-one', 'id': 101, 'visibility': 'public'},
            {'name': 'copy-two', 'id': 102},
            {'name': 'copy-three', 'id': 103, 'ignore_releases': True},
        ]
        two_copies = [
            {'name': 'copy-one', 'id': 101, 'visibility': 'public'},
            {'name': 'copy-three', 'id': 103, 'ignore_releases': True},
        ]
        cases = [
            (
                '3-copy route remove middle copy (case-insensitive)',
                _base_config(three_copies),
                'COPY-TWO',
                _base_config(two_copies),
            ),
            (
                '2-copy route remove one publishes remaining as object',
                _base_config(two_copies),
                'copy-one',
                _base_config({'name': 'copy-three', 'id': 103, 'ignore_releases': True}),
            ),
            (
                '1-copy route remove only copy removes entry',
                _base_config({'name': 'copy-three', 'id': 103, 'ignore_releases': True}),
                'copy-three',
                {'graphql': False, 'destinations': {'main': {'account_type': 'personal'}}, 'repositories': []},
            ),
            (
                '1-copy route with another destination keeps entry and other route',
                _base_config({'name': 'only-main', 'id': 101}, extra_destinations={'backup': {'account_type': 'personal'}}),
                'only-main',
                {
                    'graphql': False,
                    'default_destination': 'main',
                    'destinations': {'main': {'account_type': 'personal'}, 'backup': {'account_type': 'personal'}},
                    'repositories': [{'source': {'url': SOURCE_URL, 'id': 10}, 'mirrors': {'backup': {'name': 'backup-alpha', 'id': 900}}}],
                },
            ),
            (
                'no destination_name removes whole route',
                _base_config(three_copies, extra_destinations={'backup': {'account_type': 'personal'}}),
                '',
                {
                    'graphql': False,
                    'default_destination': 'main',
                    'destinations': {'main': {'account_type': 'personal'}, 'backup': {'account_type': 'personal'}},
                    'repositories': [{'source': {'url': SOURCE_URL, 'id': 10}, 'mirrors': {'backup': {'name': 'backup-alpha', 'id': 900}}}],
                },
            ),
            (
                'no destination_name removes whole entry when only route',
                _base_config(three_copies, other_repo=True),
                '',
                {
                    'graphql': False,
                    'destinations': {'main': {'account_type': 'personal'}},
                    'repositories': [{'source': {'url': OTHER_URL, 'id': 20}, 'mirrors': {'main': {'name': 'beta-copy', 'id': 200}}}],
                },
            ),
        ]
        for label, doc, dest_name, expected in cases:
            with self.subTest(label=label):
                gh_doc = copy.deepcopy(doc)
                fj_doc = copy.deepcopy(doc)
                gh_result = _run_github(gh_doc, destination_name=dest_name)
                fj_result = _run_forgejo(fj_doc, destination_name=dest_name)
                self.assertEqual(gh_result, expected)
                self.assertEqual(fj_result, expected)
                self.assertEqual(gh_result, fj_result)

    def test_three_copy_remove_all_one_by_one_and_idempotence(self):
        three_copies = [
            {'name': 'copy-one', 'id': 101},
            {'name': 'copy-two', 'id': 102},
            {'name': 'copy-three', 'id': 103},
        ]
        gh_state = _base_config(three_copies)
        fj_state = _base_config(three_copies)

        # Remove 1 -> 2 remain as list
        gh_state = _run_github(gh_state, destination_name='copy-two')
        fj_state = _run_forgejo(fj_state, destination_name='copy-two')
        self.assertIsInstance(gh_state['repositories'][0]['mirrors']['main'], list)
        self.assertEqual(gh_state, fj_state)

        # Remove 2 -> 1 remains as object
        gh_state = _run_github(gh_state, destination_name='copy-one')
        fj_state = _run_forgejo(fj_state, destination_name='copy-one')
        self.assertIsInstance(gh_state['repositories'][0]['mirrors']['main'], dict)
        self.assertEqual(gh_state, fj_state)

        # Remove 3 -> entry disappears
        gh_state = _run_github(gh_state, destination_name='copy-three')
        fj_state = _run_forgejo(fj_state, destination_name='copy-three')
        self.assertEqual(gh_state['repositories'], [])
        self.assertEqual(gh_state, fj_state)

        # Idempotence: removing already-removed name fails with fixed message, no change
        before_bytes = json.dumps(gh_state)
        with self.assertRaisesRegex(ValueError, '^destination copy is not configured$'):
            _run_github(gh_state, destination_name='copy-three')
        with self.assertRaisesRegex(forgejo_dispatch.DispatchError, '^destination copy is not configured$'):
            _run_forgejo(fj_state, destination_name='copy-three')
        self.assertEqual(json.dumps(gh_state), before_bytes)
        self.assertEqual(json.dumps(fj_state), before_bytes)

    def test_unknown_copy_name_leaves_config_byte_identical(self):
        doc = _base_config([{'name': 'copy-one', 'id': 101}, {'name': 'copy-two', 'id': 102}])
        for dest_name in ('missing-copy', 'copy-three'):
            with self.subTest(dest_name=dest_name):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'config.json'
                    raw = json.dumps(doc, indent=2) + '\n'
                    path.write_text(raw, encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, '^destination copy is not configured$'):
                        adhoc.main(['--config', str(path), '--urls', SOURCE_URL, '--remove', '--destination', dest_name])
                    self.assertEqual(path.read_text(encoding='utf-8'), raw)
                with self.assertRaisesRegex(forgejo_dispatch.DispatchError, '^destination copy is not configured$'):
                    _run_forgejo(doc, destination_name=dest_name)

    def test_remove_combined_with_other_options_still_refused(self):
        doc = _base_config({'name': 'copy-one', 'id': 101})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps(doc), encoding='utf-8')
            for extra_args in (['--visibility', 'private'], ['--visibility', 'public'], ['--ignore-releases', 'true']):
                with self.subTest(extra_args=extra_args):
                    with self.assertRaisesRegex(ValueError, '^remove cannot be combined with destination settings$'):
                        adhoc.main(['--config', str(path), '--urls', SOURCE_URL, '--remove', '--destination', 'copy-one', *extra_args])

        for extra_inputs in (
            {'add_to_config': True},
            {'visibility': 'private'},
            {'visibility': 'public'},
            {'ignore_releases': 'true'},
            {'ignore_releases': 'false'},
        ):
            with self.subTest(extra_inputs=extra_inputs):
                inputs = {'source_urls': SOURCE_URL, 'remove_from_config': True, 'destination_name': 'copy-one', **extra_inputs}
                with self.assertRaisesRegex(forgejo_dispatch.DispatchError, '^incompatible dispatch inputs$'):
                    forgejo_dispatch.plan_dispatch(
                        copy.deepcopy(doc),
                        inputs,
                        owner='local',
                        port=3000,
                        source_lookup=Mock(),
                        prepare_destination=Mock(),
                    )

    def test_not_configured_message_is_allowlisted_and_survives(self):
        msg = 'destination copy is not configured'
        self.assertIn(msg, SAFE_ERROR_MESSAGES)
        self.assertEqual(error_detail(ValueError(msg)), msg)
        self.assertEqual(
            forgejo_dispatch_runtime.dispatch_failure(forgejo_dispatch.DispatchError(msg)),
            msg,
        )
