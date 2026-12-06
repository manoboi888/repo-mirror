# Repository mirror

This tool copies Git branches, tags, releases, and release files from public or installation-readable repositories on GitHub, Forgejo, and GitLab into private mirror repositories on your own GitHub account or self-hosted Forgejo server. It does not copy issues, pull requests, wikis, stars, repository settings, secrets, Git LFS objects, or submodules, and it never deletes remote mirror repositories.

## How it works

You list the upstream repositories you want to mirror in a JSON manifest stored inside a separate private control repository, so your mirror list stays private even if this code repository is public. On each run, the runner reads that manifest, fetches a fresh local snapshot of each **source** (the upstream repository), and pushes it to its **destination** (the target GitHub account or Forgejo server).

- **Source:** Fetches Git refs, releases, and release files from the upstream repository using origin-restricted read-only clients.
- **Snapshot:** Creates a bare local Git snapshot, checks whether a destructive rewrite happened, and stages any release files that need byte verification.
- **Destination:** Force-updates branches and tags with explicit leases, creates missing private mirror repositories with Actions disabled, and reconciles releases and files.

## Requirements

- **Python:** Python 3.14 or newer (plus `PyJWT` for the Forgejo launcher helper, and [uv](https://docs.astral.sh/uv/) for local development).
- **GitHub runner:** A GitHub App with **Read and write** repository permissions on **Contents**, **Administration**, **Actions**, and **Workflows** (webhooks disabled), installed on the target account or organization, plus a private control repository named `<owner>/repo-mirror-config` on branch `main`.
- **Forgejo runner:** A self-hosted Forgejo instance listening on loopback HTTP (`http://127.0.0.1:<port>`, default `3000`), a Forgejo API token with repository read/write access (and organization access if mirroring to an org), a GitHub App + installation ID (required by `scheduler/auto_update.py`), a `0700` state directory, a `0700` journal directory (storing per-destination retry journals of failed release and asset uploads), and an owner-only recovery secret of at least 32 UTF-8 bytes.

## Quick start: GitHub runner

1. **Create and install the GitHub App.** Give it **Read and write** permissions on **Contents**, **Administration**, **Actions**, and **Workflows**, disable **Webhooks**, copy its **App ID**, and generate a private key (`.pem`). Install it on the dedicated personal account or organization that will hold your mirrors (`MIRROR_OWNER`), granting access to all repositories.
2. **Fork this repository and create the control repository.** Place your fork (default branch `main`, Actions enabled) and a private `<MIRROR_OWNER>/repo-mirror-config` repository (default branch `main`, containing `config.json`) under `MIRROR_OWNER`. If your fork lives under a different owner than `MIRROR_OWNER`, update `MIRROR_CONFIG_REPOSITORY` in [`.github/workflows/mirror.yml`](.github/workflows/mirror.yml).
3. **Add secrets and variables to your fork.** Under **Settings → Secrets and variables → Actions**:
   - **Secrets:** `MIRROR_APP_ID`, `MIRROR_APP_PRIVATE_KEY` (full PEM), `MIRROR_TIMESTAMP_SECRET` (at least 32 random bytes, e.g. `openssl rand -hex 32`), and optional `MIRROR_GITLAB_TOKEN` (a `gitlab.com` read token sent only to `https://gitlab.com`).
   - **Variables:** `MIRROR_OWNER` (destination account or organization) and optional `MIRROR_ACCOUNT_TYPE` (`personal` or `organization`, default `personal`). To allow multiple GitHub destination owners, also set `MIRROR_OWNERS` (comma-separated).
4. **Run the workflow.** Open **Actions → Mirror repositories → Run workflow** for a manual run, or wait for the 3-hour UTC schedule.

Starter `config.json` (one GitHub source, one GitHub destination, no numeric pins):

<!-- starter-example: github -->
```json
{
  "destinations": {
    "github": {
      "account_type": "personal"
    }
  },
  "repositories": [
    {
      "source": {
        "url": "https://github.com/example-owner/example-repo"
      },
      "mirrors": {
        "github": {}
      }
    }
  ]
}
```

## Quick start: Forgejo runner

1. **Prepare Forgejo and credentials.** Run Forgejo on `http://127.0.0.1:3000`, create a dedicated mirror account or organization, save its API token in an owner-only file (`chmod 600`), and generate a 32+ byte recovery secret (`chmod 600`) and a persistent journal directory (`chmod 700`).
2. **Install the launcher outside any checkout.** Copy [`scheduler/auto_update.py`](scheduler/auto_update.py) and [`scheduler/github_app.py`](scheduler/github_app.py) into a `0700` directory, and create a separate `0700` `--state-dir`. Find your App installation ID for `--installation` by running `python3 scheduler/github_app.py --app-id <APP_ID> --private-key-file /path/to/app.pem inspect` (or copy it from the GitHub App installation page URL).
3. **Create a private control repository.** Either create a private Forgejo repository (`--forgejo-config-repo mirror-owner/mirror-config` and its numeric `--forgejo-config-id`) pre-seeded on `main` with `config.json`, `failures.json` (`{"version": 1, "journals": {}}`), and `migrations.json` (`{"version": 1, "migrations": {}, "signatures": {}}`), **or** store `config-forgejo.json` in a private GitHub repository (`--config-repo mirror-owner/repo-mirror-config`).
4. **Install the workflow and wrapper.** Copy [`scheduler/forgejo-actions.yml`](scheduler/forgejo-actions.yml) to `.forgejo/workflows/mirror.yml` in a separate private workflow repository, replace the five `@...@` placeholders, and point `@LAUNCHER_WRAPPER@` at an executable wrapper script on the runner's `PATH` or an absolute path. See [`scheduler/README.md`](scheduler/README.md) for all flags, lock files, and the pilot checklist.

Starter `config.json` (one GitHub source, one Forgejo destination, no numeric pins):

<!-- starter-example: forgejo -->
```json
{
  "destinations": {
    "local": {}
  },
  "repositories": [
    {
      "source": {
        "url": "https://github.com/example-owner/example-repo"
      },
      "mirrors": {
        "local": {}
      }
    }
  ]
}
```

## Configuration reference

Both runners read a named JSON manifest with `destinations` and `repositories`, plus optional `authentications`, `default_destination`, `auto_discoveries`, `host_concurrency_limits`, and `wipe_detection`. Duplicate JSON keys and unknown fields are rejected.

### `authentications`

An **authentication** is a named credential provider referenced by a destination profile. Each key must match `[a-z][a-z0-9-]*`. Supported types are `github-app` (`app_id` and `private_key`) and `forgejo-token` (`token`). Each secret field uses `{"from_env": "ENV_NAME"}` or `{"from_file": "/abs/path"}` (owner-only regular file, not a symlink, no group/other permissions). Default: omitted (uses ambient runner credentials).

```json
{
  "authentications": {
    "mirrorbot": {
      "type": "github-app",
      "app_id": {"from_env": "MIRROR_APP_ID"},
      "private_key": {"from_env": "MIRROR_APP_PRIVATE_KEY"}
    }
  }
}
```

### `default_destination`

The profile key in `destinations` used when a run does not specify `MIRROR_DESTINATION`, `--destination`, or manual dispatch `destination` / `input_07_destination`. Required whenever `destinations` declares more than one profile. Default: the sole key in `destinations` when only one profile exists.

```json
{
  "default_destination": "github"
}
```

### `destinations`

A required map of named destination profiles. Each profile is either an explicit profile (`type`, `url`, `owner`, `auth` referencing `authentications`) or an ambient-credential profile (`{"account_type": "personal"}` or `{"account_type": "organization"}`; Forgejo also accepts `{}`). Explicit profiles always use `"personal"` on GitHub, so GitHub organization destinations (`MIRROR_ACCOUNT_TYPE=organization`) must use `{"account_type": "organization"}` and omit `authentications`. Two profiles cannot share the same `(url origin, owner)` namespace, and each runner only supports its own destination provider (`github` or `forgejo`). Default: none (required).

```json
{
  "destinations": {
    "github": {
      "type": "github",
      "url": "https://github.com",
      "owner": "mirror-owner",
      "auth": "mirrorbot"
    }
  }
}
```

### `repositories`

A required array mapping each `source` (`url`, optional `type`, optional positive integer `id`) to `mirrors`. A **route** (`mirrors.<destination>`) connects one source to one destination profile; it holds either one **copy** (a mirror object) or a non-empty array of copies (each with a unique `name` and `id` under that destination). Optional mirror fields are `name`, `id`, `visibility` (`"private"` default, or `"public"`), `ignore_releases` (`false` default), and `legacy` (signed relocation binding). Default mirror names are `mirror-<owner>-<repo>` on GitHub and `<repo>` for explicit entries on Forgejo (nested GitLab owners replace `/` with `-`). Default: none (required, may be `[]` when using `auto_discoveries`).

For explicit GitLab entries, the GitHub runner requires **both** `source.id` and `mirrors.<profile>.id` pins, while the Forgejo runner requires `source.id` only.

<!-- gitlab-example: github-project -->
```json
{
  "authentications": {
    "mirrorbot": {
      "type": "github-app",
      "app_id": {"from_env": "MIRROR_APP_ID"},
      "private_key": {"from_env": "MIRROR_APP_PRIVATE_KEY"}
    }
  },
  "destinations": {"github": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"}},
  "repositories": [
    {"source": {"type": "gitlab", "url": "https://gitlab.com/team/sub/project", "id": 42},
     "mirrors": {"github": {"name": "mirror-project", "id": 99}}}
  ]
}
```

For self-hosted Forgejo:

<!-- gitlab-example: forgejo-project -->
```json
{
  "destinations": {"local": {}},
  "repositories": [
    {"source": {"type": "gitlab", "url": "https://gitlab.com/team/sub/project", "id": 42},
     "mirrors": {"local": {"name": "mirror-project", "id": 99}}}
  ]
}
```

### `auto_discoveries`

An optional array of rules that onboard all exposed repositories from an upstream owner or direct GitLab group (subgroups and shared projects are excluded) before workers start. Rules require an authoritative control repository and pin the numeric owner `id` (required up front for every GitLab rule; pinned on first discovery for GitHub and Forgejo). Optional per-rule fields are `type`, `id`, `visibility` (`"private"` default), `ignore_releases` (`false` default), `destination_name_prefix` (`mirror-<owner>` default), `exclude` (`[]` default), and `overrides` (`{}` default). Pre-existing unpinned destinations are never adopted. Default: `[]`. See [docs/auto-discoveries.md](docs/auto-discoveries.md) for the full schema and workflow behavior.

<!-- gitlab-example: github-group -->
```json
{
  "authentications": {
    "mirrorbot": {
      "type": "github-app",
      "app_id": {"from_env": "MIRROR_APP_ID"},
      "private_key": {"from_env": "MIRROR_APP_PRIVATE_KEY"}
    }
  },
  "destinations": {"github": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"}},
  "repositories": [],
  "auto_discoveries": [
    {"type": "gitlab", "url": "https://gitlab.com/team/sub", "id": 7}
  ]
}
```

For self-hosted Forgejo (pass `--asset-max-bytes` between `1` and `2147483647` after `--` whenever GitLab sources are configured):

<!-- gitlab-example: forgejo-group -->
```json
{
  "destinations": {"local": {}},
  "repositories": [],
  "auto_discoveries": [
    {"type": "gitlab", "url": "https://gitlab.com/team/sub", "id": 7}
  ]
}
```

### `host_concurrency_limits`

An optional map capping concurrent workers per lower-case source hostname (with optional `:port`). Keys must be lower-case hostnames or `"default"`, with positive integer values. Defaults: `16` on the GitHub runner and `4` (`--jobs`, range `1`–`64`) on the Forgejo scheduler.

```json
{
  "host_concurrency_limits": {"default": 16, "forgejo.example": 4}
}
```

### `wipe_detection`

An optional object tuning when a destructive rewrite on the source default branch triggers a **wipe archive** (a private `<mirror>-wipe-<UTC timestamp>` repository holding Git refs and reachable objects only) before force-updating. A push triggers a wipe archive only when **both** integer percentages (`1`–`100`) are met: `file_loss_percent` (default `75`) and `commit_loss_percent` (default `75`).

```json
{
  "wipe_detection": {"file_loss_percent": 75, "commit_loss_percent": 75}
}
```

## Running a mirror

- **Scheduled:** The GitHub workflow runs every 3 hours (`0 */3 * * *` UTC; GitHub disables schedules in public repositories after 60 days of inactivity). The Forgejo workflow uses `@SCHEDULE_CRON@` and `@SCHEDULE_TIMEZONE@`.
- **Manual dispatch:** Both [`.github/workflows/mirror.yml`](.github/workflows/mirror.yml) and [`scheduler/forgejo-actions.yml`](scheduler/forgejo-actions.yml) accept seven inputs (`input_01_*`..`input_07_*` on Forgejo): `source_urls` (comma-separated exact HTTPS URLs; blank mirrors everything; owner URLs work on GitHub only), `add_to_config`, `destination_name` (one repository URL only), `visibility` (new destinations only), `remove_from_config` (removes the selected destination route—or a single named copy when paired with `destination_name`—from config without deleting remote mirrors), `ignore_releases` (`keep`, `true`, `false`), and `destination` / `input_07_destination`.
- **Selected destination:** Each run processes one destination profile. Select it via `default_destination`, `MIRROR_DESTINATION`, `--destination` (Forgejo), or the dispatch `destination` / `input_07_destination` input. Passing two conflicting non-empty selections fails the run.
- **One-time source:** Leave `add_to_config` unticked and enter `source_urls` to mirror a GitHub or Forgejo repository once without saving it to config (GitHub runner rejects unconfigured one-time GitLab URLs; Forgejo dispatch supports one-time `gitlab.com` URLs via runtime lookup).

On the GitHub runner, supplying a new `destination_name` with `add_to_config=true` appends another copy (and mirrors only that new copy for the run) when the existing route is already a list or its single entry is pinned (`id`); if the single entry is unpinned, it renames that entry instead. Forgejo manual dispatch does not add copies.

On both runners, pairing `remove_from_config=true` with `destination_name` and one `source_urls` repository URL removes only that named copy from the selected destination's route (removing the route key when its last copy is removed, and removing the `repositories[]` entry when no destination routes remain). Combining `remove_from_config=true` with `add_to_config`, `visibility`, or `ignore_releases` is rejected, the `mirror` job is skipped on remove runs, and no remote repository is ever deleted.

## Failures, retries and the journal

A **journal** (`failures.json`) records failed release or asset uploads as hashed entries so subsequent runs retry them even outside the normal release window. A single failed repository or release does not stop the rest of the batch, though the batch exits non-zero.

- **GitHub runner:** `failures.json` lives on `main` in the private control repository. Workflow `concurrency` (`repository-mirror`, `cancel-in-progress: false`) serializes runs. `Save failure journal` commits an `Update asset failure journal` commit only when `failures.json` changed; if the mirror step was cancelled or its outcome is unknown, it writes nothing so the next run re-derives failures from destination state.
- **Forgejo runner:** Per-destination retry journals live in the local `--journal-dir` directory and are aggregated into `failures.json` when using `--forgejo-config-repo`.
- **Relocations and recovery:** When a pinned source moves on the same origin with unchanged `source.id`, post-batch migrations rename derived destinations and update config via `migrations.json`. If a pinned GitHub or Forgejo source is deleted (HTTP 404) and recreated with shared commit lineage, the runner renames the old mirror to a wipe archive, creates a fresh destination, and re-pins IDs (`recovered=N` on GitHub, `, N recovered` on Forgejo). Manual relocation attestation uses `python -m repo_mirror.migration_attestation --claim claim.json --i-verified-history` (see [docs/gitlab-sources.md](docs/gitlab-sources.md)).

Completed repositories with no commit, tag, or release activity for 365 days (`--inactive-after-days` on `mirror.py` or `forgejo_sync.py`, `0` disables) are reported as warnings.

## Safety and limits

- **Credentials cannot be redirected:** Source credentials are never declared in config, and the selected explicit destination `owner` must match the runner-side allowlist (`DESTINATION_OWNER` / `DESTINATION_OWNERS` on GitHub, `--owner` on Forgejo). Multi-owner allowlists on GitHub (`MIRROR_OWNERS` / `DESTINATION_OWNERS`) are unit-tested only because no second GitHub App installation exists yet.
- **Loopback-only Forgejo:** Explicit Forgejo destination profiles allow credential-free loopback HTTP URLs (`localhost`, `127.0.0.1`, or `::1`) in schema validation, but the runner requires the literal `http://127.0.0.1:<port>` form.
- **Dedicated mirror account or organization:** The runner deletes refs and changes repository/Actions settings, so mirrors must live in a dedicated account or organization.
- **Workflow and control repository trust boundary:** Anyone who can edit the workflow or the control repository's `main` can execute code with the App's permissions.
- **Non-atomic runs:** A run is not atomic: a mid-run failure can leave partial refs/releases or an unpinned destination that needs inspection before retrying.
- **Back up `MIRROR_TIMESTAMP_SECRET`:** `MIRROR_TIMESTAMP_SECRET` must be backed up and kept out of Git; losing or rotating it invalidates recovery markers.
- **Source marker required for updates:** Removing the source marker from a mirror's description stops updates.
- **Multi-copy transition refusal:** Routes with two or more copies under one destination fail closed for automatic source-identity transitions (relocation, recreate recovery, or adoption) and require manual reconciliation.
- **No deletion of remote repositories:** Removing a source from config or disabling an `auto_discoveries` rule never deletes remote mirror repositories.
- **Source and sync scope:** Forgejo and GitLab sources are read as public repositories only; private GitHub sources work only when your GitHub App installation can read them. After initial mirror creation, later runs check only the first listed release, latest release, missing releases, visible drafts, pending releases, and previously failed releases. Source release timestamps are not copied, and file checks download bytes when trusted SHA-256 digests are unavailable.

See [docs/operations.md](docs/operations.md) for release selection, file verification, asset retries, and seeding details.

## Troubleshooting

- **`Unresolved failure journal run; reconcile before mirroring`:** A legacy `.failure-journal-in-progress` file exists on `main` in the control repository. Reconcile destination state and any recovery artifact, then delete `.failure-journal-in-progress` from `main`.
- **`Config changed since testing; refusing mirror`:** The control repository's `config.json` changed between `configure` and `mirror`. Re-run the workflow.
- **`default_destination is required when multiple destinations are declared`:** Set `default_destination` in config to one of the keys in `destinations`.
- **`conflicting destination selection`:** Clear or align `MIRROR_DESTINATION`, `--destination`, and manual dispatch `destination` / `input_07_destination` so only one destination profile is selected.
- **`destination owner is not allowed`:** Ensure the selected destination `owner` is in `MIRROR_OWNER` / `MIRROR_OWNERS` (GitHub) or matches `--owner` (Forgejo).
- **`destination provider mismatch`:** Use a `github` destination profile on the GitHub runner and a `forgejo` destination profile on the Forgejo runner.
- **`auto-discovery returned zero repositories for a rule with existing entries`:** Upstream returned 0 repositories for an active rule; verify upstream availability and credentials before retrying.
- **`ambiguous source URL matches both an auto-discovery rule and a repository entry` / `overlapping auto-discovery rule and child repository URL`:** Pass either the owner URL or the repository URL, not both.
- **`one-time mirroring is not supported for owner URLs; enable add_to_config`:** Tick `add_to_config` when dispatching an owner URL on GitHub.
- **`destination name is derived per repository for a discovery rule`:** Leave `destination_name` blank when dispatching an owner URL.
- **`legacy configuration format is no longer supported`:** Migrate the manifest from legacy `sources` / `destination_account_type` to `destinations` and `repositories`.

## Development and tests

```sh
uv sync                                          # install dependencies and dev tools
uv run python -m unittest discover -s tests      # run unit tests
uv run ruff check .                              # lint
uv run ruff format .                             # format
uv run ty check repo_mirror mirror.py            # type check
```

To run the GitHub runner locally against a test destination:

```sh
export DESTINATION_OWNER=mirror-owner
export MIRROR_TIMESTAMP_SECRET="$(openssl rand -hex 32)"
export MIRROR_APP_ID=...
export MIRROR_APP_PRIVATE_KEY="$(cat /path/to/app.pem)"
uv run python mirror.py --config /path/to/config.json
```

## License

Licensed under the [MIT License](LICENSE).
