import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from repo_mirror import adhoc, cli, forgejo_sync
from repo_mirror.source_filter import filter_plan


def _make_config(mirrors):
    return {
        "destinations": {"main": {"account_type": "personal"}},
        "repositories": [
            {
                "source": {"url": "https://github.com/ufm42/wobkot", "id": 101},
                "mirrors": {"main": mirrors},
            }
        ],
    }


class MultiCopyAddToConfigTests(unittest.TestCase):
    def test_pinned_single_route_new_name_appends_unpinned_copy(self):
        cfg = _make_config({
            "name": "mirror-ufm42-wobkot",
            "id": 201,
            "visibility": "public",
            "ignore_releases": True,
        })
        changed = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-wobkot-alt-test",
            visibility="private",
            ignore_releases=False,
        )
        self.assertTrue(changed)
        route = cfg["repositories"][0]["mirrors"]["main"]
        self.assertIsInstance(route, list)
        self.assertEqual(len(route), 2)
        self.assertEqual(
            route[0],
            {
                "name": "mirror-ufm42-wobkot",
                "id": 201,
                "visibility": "public",
                "ignore_releases": True,
            },
        )
        self.assertEqual(
            route[1],
            {"name": "mirror-wobkot-alt-test", "visibility": "private"},
        )
        self.assertNotIn("id", route[1])

    def test_pinned_single_route_same_name_stays_single_object(self):
        cfg = _make_config({
            "name": "mirror-ufm42-wobkot",
            "id": 201,
            "visibility": "public",
        })
        changed = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-ufm42-wobkot",
        )
        self.assertFalse(changed)
        route = cfg["repositories"][0]["mirrors"]["main"]
        self.assertIsInstance(route, dict)
        self.assertEqual(
            route,
            {"name": "mirror-ufm42-wobkot", "id": 201, "visibility": "public"},
        )

    def test_unpinned_single_route_new_name_renames_in_place(self):
        cfg = _make_config({"name": "mirror-ufm42-wobkot", "visibility": "public"})
        changed = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-wobkot-renamed",
        )
        self.assertTrue(changed)
        route = cfg["repositories"][0]["mirrors"]["main"]
        self.assertIsInstance(route, dict)
        self.assertEqual(
            route,
            {"name": "mirror-wobkot-renamed", "visibility": "public"},
        )

    def test_array_route_appends_new_and_updates_existing_without_duplicate(self):
        cfg = _make_config([
            {"name": "mirror-ufm42-wobkot", "id": 201, "visibility": "public"},
            {"name": "mirror-wobkot-alt-test", "visibility": "private"},
        ])
        changed_append = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-wobkot-third",
            visibility="public",
        )
        self.assertTrue(changed_append)
        route = cfg["repositories"][0]["mirrors"]["main"]
        self.assertEqual(len(route), 3)
        self.assertEqual(route[2], {"name": "mirror-wobkot-third", "visibility": "public"})

        changed_update = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-wobkot-alt-test",
            ignore_releases=True,
        )
        self.assertTrue(changed_update)
        route = cfg["repositories"][0]["mirrors"]["main"]
        self.assertEqual(len(route), 3)
        self.assertEqual(
            route[1],
            {"name": "mirror-wobkot-alt-test", "visibility": "private", "ignore_releases": True},
        )
        self.assertNotIn("ignore_releases", route[0])

    def test_pinned_single_route_new_name_second_call_is_noop(self):
        cfg = _make_config({"name": "mirror-ufm42-wobkot", "id": 201})
        first = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-wobkot-alt-test",
        )
        second = adhoc.add_to_config(
            cfg,
            "https://github.com/ufm42/wobkot",
            destination="mirror-wobkot-alt-test",
        )
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(
            cfg["repositories"][0]["mirrors"]["main"],
            [{"name": "mirror-ufm42-wobkot", "id": 201}, {"name": "mirror-wobkot-alt-test"}],
        )


class MultiCopySourceFilterTests(unittest.TestCase):
    def setUp(self):
        self.copy1 = (
            1,
            {
                "type": "github",
                "base_url": "https://github.com",
                "owner": "ufm42",
                "mirror": {"name": "mirror-ufm42-wobkot", "source_id": 101, "destination_id": 201},
            },
            "wobkot",
        )
        self.copy2 = (
            2,
            {
                "type": "github",
                "base_url": "https://github.com",
                "owner": "ufm42",
                "mirror": {"name": "mirror-wobkot-alt-test", "source_id": 101},
            },
            "wobkot",
        )
        self.other = (
            3,
            {
                "type": "github",
                "base_url": "https://github.com",
                "owner": "ufm42",
                "mirror": {"name": "mirror-ufm42-other"},
            },
            "other",
        )
        self.plan = [self.copy1, self.copy2, self.other]

    def test_two_copy_plan_one_url_selects_both_in_plan_order(self):
        selected = filter_plan(
            self.plan,
            "https://github.com/ufm42/wobkot",
            case_insensitive=True,
        )
        self.assertEqual(selected, [self.copy1, self.copy2])

    def test_two_copy_plan_unrelated_url_selects_only_that_entry(self):
        selected = filter_plan(
            self.plan,
            "https://github.com/ufm42/other",
            case_insensitive=True,
        )
        self.assertEqual(selected, [self.other])

    def test_single_copy_plan_unchanged_and_unknown_rejected(self):
        single_plan = [self.copy1, self.other]
        self.assertEqual(
            filter_plan(single_plan, "https://github.com/ufm42/wobkot"),
            [self.copy1],
        )
        with self.assertRaisesRegex(ValueError, "unknown or unsupported source repository URL"):
            filter_plan(single_plan, "https://github.com/ufm42/missing")

    def test_rule_url_behaviour_unchanged(self):
        rule_plan = [
            (
                1,
                {
                    "type": "github",
                    "base_url": "https://github.com",
                    "owner": "alice",
                    "discovered_by": "https://github.com/alice",
                },
                "alpha",
            ),
            (
                2,
                {
                    "type": "github",
                    "base_url": "https://github.com",
                    "owner": "alice",
                    "discovered_by": "https://github.com/alice",
                },
                "beta",
            ),
        ]
        self.assertEqual(
            filter_plan(rule_plan, "https://github.com/Alice", case_insensitive=True),
            rule_plan,
        )
        with self.assertRaisesRegex(ValueError, "overlapping auto-discovery rule"):
            filter_plan(
                rule_plan,
                "https://github.com/Alice,https://github.com/Alice/alpha",
                case_insensitive=True,
            )


class MultiCopyEndToEndTests(unittest.TestCase):
    def test_cli_main_filtered_two_copy_mirrors_both_and_counts_both(self):
        config = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {
                    "source": {"url": "https://github.com/ufm42/wobkot", "id": 101},
                    "mirrors": {
                        "main": [
                            {"name": "mirror-ufm42-wobkot", "id": 201},
                            {"name": "mirror-wobkot-alt-test"},
                        ]
                    },
                },
                {
                    "source": {"url": "https://github.com/ufm42/other", "id": 102},
                    "mirrors": {"main": {"name": "mirror-ufm42-other", "id": 202}},
                },
            ],
        }
        env = {
            "MIRROR_TIMESTAMP_SECRET": "test",
            "GH_TOKEN": "token",
            "DESTINATION_OWNER": "dest",
            "MIRROR_SOURCE_URLS": "https://github.com/ufm42/wobkot",
        }
        mirrored_names = []

        def fake_mirror_repository(source, name, owner, src, dst, token, account_type="organization", **kwargs):
            mirrored_names.append(source["mirror"]["name"])
            return None

        stderr_buf = io.StringIO()
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            json.dump(config, f)
            f.flush()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "get_existing", return_value=None),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror_repository),
                contextlib.redirect_stderr(stderr_buf),
            ):
                result = cli.main(["--config", f.name])

        self.assertEqual(result, [])
        self.assertCountEqual(mirrored_names, ["mirror-ufm42-wobkot", "mirror-wobkot-alt-test"])
        self.assertIn(
            "summary sources=3 discovery_failed=0 repositories=2 succeeded=2 failed=0",
            stderr_buf.getvalue(),
        )

    def test_cli_main_filtered_two_copy_with_destination_name_mirrors_only_named_copy(self):
        config = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {
                    "source": {"url": "https://github.com/ufm42/wobkot", "id": 101},
                    "mirrors": {
                        "main": [
                            {"name": "mirror-ufm42-wobkot", "id": 201},
                            {"name": "mirror-wobkot-alt-test"},
                        ]
                    },
                },
                {
                    "source": {"url": "https://github.com/ufm42/other", "id": 102},
                    "mirrors": {"main": {"name": "mirror-ufm42-other", "id": 202}},
                },
            ],
        }
        env = {
            "MIRROR_TIMESTAMP_SECRET": "test",
            "GH_TOKEN": "token",
            "DESTINATION_OWNER": "dest",
            "MIRROR_SOURCE_URLS": "https://github.com/ufm42/wobkot",
            "MIRROR_DESTINATION_NAME": "mirror-wobkot-alt-test",
        }
        mirrored_names = []

        def fake_mirror_repository(source, name, owner, src, dst, token, account_type="organization", **kwargs):
            mirrored_names.append(source["mirror"]["name"])
            return None

        stderr_buf = io.StringIO()
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            json.dump(config, f)
            f.flush()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "get_existing", return_value=None),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror_repository),
                contextlib.redirect_stderr(stderr_buf),
            ):
                result = cli.main(["--config", f.name])

        self.assertEqual(result, [])
        self.assertEqual(mirrored_names, ["mirror-wobkot-alt-test"])
        self.assertIn(
            "summary sources=3 discovery_failed=0 repositories=1 succeeded=1 failed=0",
            stderr_buf.getvalue(),
        )

    def test_cli_main_filtered_two_copy_with_unknown_destination_name_refuses(self):
        config = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {
                    "source": {"url": "https://github.com/ufm42/wobkot", "id": 101},
                    "mirrors": {
                        "main": [
                            {"name": "mirror-ufm42-wobkot", "id": 201},
                            {"name": "mirror-wobkot-alt-test"},
                        ]
                    },
                },
            ],
        }
        env = {
            "MIRROR_TIMESTAMP_SECRET": "test",
            "GH_TOKEN": "token",
            "DESTINATION_OWNER": "dest",
            "MIRROR_SOURCE_URLS": "https://github.com/ufm42/wobkot",
            "MIRROR_DESTINATION_NAME": "nonexistent-copy",
        }
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            json.dump(config, f)
            f.flush()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "get_existing", return_value=None),
            ):
                with self.assertRaisesRegex(ValueError, "cannot rename multi-copy destination"):
                    cli.main(["--config", f.name])

    def test_cli_main_single_copy_with_new_destination_name_renames_in_memory(self):
        config = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {
                    "source": {"url": "https://github.com/ufm42/wobkot", "id": 101},
                    "mirrors": {"main": {"name": "mirror-ufm42-wobkot", "id": 201}},
                },
            ],
        }
        env = {
            "MIRROR_TIMESTAMP_SECRET": "test",
            "GH_TOKEN": "token",
            "DESTINATION_OWNER": "dest",
            "MIRROR_SOURCE_URLS": "https://github.com/ufm42/wobkot",
            "MIRROR_DESTINATION_NAME": "renamed-copy",
        }
        mirrored_names = []

        def fake_mirror_repository(source, name, owner, src, dst, token, account_type="organization", **kwargs):
            mirrored_names.append(source["mirror"]["name"])
            return None

        stderr_buf = io.StringIO()
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            json.dump(config, f)
            f.flush()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "get_existing", return_value=None),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror_repository),
                contextlib.redirect_stderr(stderr_buf),
            ):
                result = cli.main(["--config", f.name])

        self.assertEqual(result, [])
        self.assertEqual(mirrored_names, ["renamed-copy"])
        self.assertIn(
            "summary sources=1 discovery_failed=0 repositories=1 succeeded=1 failed=0",
            stderr_buf.getvalue(),
        )

    def test_cli_main_one_time_source_with_destination_name_uses_custom_name(self):
        config = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {
                    "source": {"url": "https://github.com/ufm42/other", "id": 102},
                    "mirrors": {"main": {"name": "mirror-ufm42-other", "id": 202}},
                },
            ],
        }
        env = {
            "MIRROR_TIMESTAMP_SECRET": "test",
            "GH_TOKEN": "token",
            "DESTINATION_OWNER": "dest",
            "MIRROR_SOURCE_URLS": "https://github.com/ufm42/one-time",
            "MIRROR_DESTINATION_NAME": "custom-one-time",
        }
        mirrored_names = []

        def fake_mirror_repository(source, name, owner, src, dst, token, account_type="organization", **kwargs):
            mirrored_names.append(source["mirror"]["name"])
            return None

        stderr_buf = io.StringIO()
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            json.dump(config, f)
            f.flush()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "get_existing", return_value=None),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror_repository),
                contextlib.redirect_stderr(stderr_buf),
            ):
                result = cli.main(["--config", f.name])

        self.assertEqual(result, [])
        self.assertEqual(mirrored_names, ["custom-one-time"])
        self.assertIn(
            "summary sources=2 discovery_failed=0 repositories=1 succeeded=1 failed=0",
            stderr_buf.getvalue(),
        )

    def test_forgejo_sync_main_two_copy_with_destination_profile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            token_file = root / "token"
            token_file.write_text("forgejo-token\n", encoding="utf-8")
            os.chmod(token_file, 0o600)

            secret_file = root / "secret"
            secret_file.write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)

            journal_dir = root / "journal"
            journal_dir.mkdir(mode=0o700)

            config = {
                "default_destination": "main",
                "destinations": {
                    "main": {"account_type": "personal"},
                    "forgejo-alt": {"account_type": "personal"},
                },
                "repositories": [
                    {
                        "source": {"url": "https://github.com/ufm42/wobkot", "id": 101},
                        "mirrors": {
                            "forgejo-alt": [
                                {"name": "wobkot", "id": 201},
                                {"name": "wobkot-alt"},
                            ]
                        },
                    },
                    {
                        "source": {"url": "https://github.com/ufm42/other", "id": 102},
                        "mirrors": {"forgejo-alt": {"name": "other", "id": 202}},
                    },
                ],
            }
            config_file = root / "config.json"
            config_file.write_text(json.dumps(config), encoding="utf-8")

            ensured_names = []

            class FakeDest:
                def begin_initialization(self, name, recovery_identity, **kwargs):
                    ensured_names.append(name)
                    self.run_pin = (201 if name == "wobkot" else 203, f"[repo-mirror: github:https://github.com/ufm42/wobkot]")
                    return False

                def revalidate(self, *a, **kw):
                    pass

            src_api = SimpleNamespace(
                request=lambda *a, **kw: {
                    "id": 101,
                    "full_name": "ufm42/wobkot",
                    "clone_url": "https://github.com/ufm42/wobkot.git",
                },
                pages=lambda *a, **kw: [],
            )
            source_obj = {"type": "github", "base_url": "https://api.github.com", "owner": "ufm42"}
            src_adapter = SimpleNamespace(list_releases=lambda: [])
            dst_adapter = SimpleNamespace(
                list_releases=lambda: [],
                target="http://127.0.0.1:3300/local/wobkot",
                retried_tags=set(),
            )

            for dest_args, env_override in (
                (["--destination", "forgejo-alt"], {}),
                ([], {"MIRROR_DESTINATION": "forgejo-alt"}),
            ):
                ensured_names.clear()
                with (
                    patch.dict(os.environ, {"GITHUB_TOKEN": "gh-tok", **env_override}, clear=True),
                    patch.object(forgejo_sync, "ForgejoDestination", return_value=FakeDest()),
                    patch.object(forgejo_sync, "source_pipeline", return_value=(source_obj, "tok", src_api, "wobkot")),
                    patch.object(forgejo_sync, "ForgejoSourceAdapter", return_value=src_adapter),
                    patch.object(forgejo_sync, "ForgejoDestinationAdapter", return_value=dst_adapter),
                    patch.object(forgejo_sync, "validate_source_release_listing"),
                    patch.object(forgejo_sync, "validate_source_latest"),
                    patch.object(forgejo_sync, "fetch_source_latest", return_value=None),
                    patch("repo_mirror.repository.fetch_source_latest", return_value=None),
                    patch.object(forgejo_sync, "sync_refs", return_value=0),
                    patch.object(forgejo_sync, "snapshot_refs", return_value=(None, {}, {})),
                    patch.object(forgejo_sync, "destination_locks"),
                ):
                    code = forgejo_sync.main([
                        "--config", str(config_file),
                        "--port", "3300",
                        "--owner", "local",
                        "--token-file", str(token_file),
                        "--timestamp-secret-file", str(secret_file),
                        "--use-github-token",
                        "--journal-dir", str(journal_dir),
                        "--source", "https://github.com/ufm42/wobkot",
                        *dest_args,
                    ])

                self.assertEqual(code, 0)
                self.assertEqual(ensured_names, ["wobkot", "wobkot-alt"])


if __name__ == "__main__":
    unittest.main()
