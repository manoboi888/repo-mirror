import subprocess
import sys
import unittest
from pathlib import Path

from repo_mirror.journal_sync import journal_needs_commit, main

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/mirror.yml'


class JournalSyncTests(unittest.TestCase):
    def test_decision_matrix(self):
        cases = [
            ('absent/absent', False, None, None, False),
            ('absent/absent-empty-str', False, '', '', False),
            ('present/absent', True, 'a' * 40, None, True),
            ('present/absent-empty-str', True, 'a' * 40, '', True),
            ('absent/present', False, None, 'b' * 40, True),
            ('equal', True, 'a' * 40, 'a' * 40, False),
            ('different', True, 'a' * 40, 'b' * 40, True),
        ]
        for label, local_present, local_blob, remote_blob, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(
                    journal_needs_commit(local_present, local_blob, remote_blob),
                    expected,
                )

    def test_present_without_local_blob_raises(self):
        with self.assertRaises(ValueError):
            journal_needs_commit(True, None, None)
        with self.assertRaises(ValueError):
            journal_needs_commit(True, '', 'b' * 40)

    def test_cli_outputs_commit_or_skip(self):
        repo_root = Path(__file__).resolve().parents[1]
        for args, expected in [
            (['--remote-blob', 'missing'], 'skip'),
            (['--local-present', '--local-blob', 'abc', '--remote-blob', 'missing'], 'commit'),
            (['--remote-blob', 'def'], 'commit'),
            (['--local-present', '--local-blob', 'abc', '--remote-blob', 'abc'], 'skip'),
            (['--local-present', '--local-blob', 'abc', '--remote-blob', 'def'], 'commit'),
        ]:
            with self.subTest(args=args):
                proc = subprocess.run(
                    [sys.executable, '-m', 'repo_mirror.journal_sync', *args],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(proc.stdout.strip(), expected)

    def test_cli_main_direct(self):
        self.assertEqual(main(['--remote-blob', 'missing']), 0)

    def test_workflow_shape_without_fence(self):
        text = WORKFLOW.read_text()
        self.assertNotIn('Fence mirror failure journal', text)
        self.assertNotIn('failure-journal-marker', text)
        self.assertNotIn('retaining fence', text)
        self.assertNotIn('update-index --add --cacheinfo "100644,$marker,.failure-journal-in-progress"', text)
        self.assertNotIn('update-index --force-remove .failure-journal-in-progress', text)

        # Legacy fence fail-closed check remains.
        self.assertIn('git cat-file -e "$current:.failure-journal-in-progress"', text)
        self.assertIn('Unresolved failure journal run; reconcile before mirroring', text)

        # Save step compares via journal_sync before pushing.
        save_step = text.split('      - name: Save failure journal\n', 1)[1].split('\n      - name:', 1)[0]
        self.assertIn('repo_mirror.journal_sync', save_step)
        self.assertLess(
            save_step.index('repo_mirror.journal_sync'),
            save_step.index('git -c core.hooksPath=/dev/null push --force-with-lease'),
        )

        # Recovery artifact upload remains.
        upload_step = text.split('      - name: Upload failure journal recovery\n', 1)[1]
        self.assertIn('actions/upload-artifact@', upload_step)
        self.assertIn("steps.save-journal.outcome == 'failure' && steps.prepare-journal.outputs.present == 'true'", upload_step)
        self.assertIn('path: ${{ runner.temp }}/failure-journal-recovery/failures.json', upload_step)
        self.assertIn('if-no-files-found: error', upload_step)


if __name__ == '__main__':
    unittest.main()
