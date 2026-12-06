"""Decide whether the GitHub failure journal needs a commit."""

from __future__ import annotations

import argparse
import sys


def journal_needs_commit(
    local_blob_present: bool,
    local_blob: str | None,
    remote_blob: str | None,
) -> bool:
    """Return True when the local failure journal differs from the remote blob."""
    remote = remote_blob or None
    if not local_blob_present:
        return remote is not None
    if not local_blob:
        raise ValueError('local_blob must be provided when local_blob_present is True')
    return local_blob != remote


def _normalize_remote_blob(value: str | None) -> str | None:
    if not value or value == 'missing':
        return None
    return value


def main(argv: list[str] | None = None) -> int:
    """Print 'commit' when a commit is needed, 'skip' otherwise."""
    parser = argparse.ArgumentParser(description='Decide whether the failure journal needs a commit.')
    parser.add_argument('--local-present', action='store_true', help='Whether local failures.json is present.')
    parser.add_argument('--local-blob', default='', help='Git blob SHA of local failures.json.')
    parser.add_argument('--remote-blob', default='', help='Git blob SHA of remote failures.json or "missing".')
    args = parser.parse_args(argv)
    needs_commit = journal_needs_commit(
        args.local_present,
        args.local_blob or None,
        _normalize_remote_blob(args.remote_blob),
    )
    print('commit' if needs_commit else 'skip')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
