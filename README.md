# SyncNextcloudImmich

Containerized FastAPI service that syncs files and tags between **Nextcloud** and **Immich**.

It exposes three jobs as HTTP endpoints, each meant to be triggered on a schedule (e.g. cron hitting the API):

| Job | Endpoint | What it does |
| --- | --- | --- |
| **File upload** | `POST /sync/` | Uploads each user's Nextcloud folder into Immich via the external `immich-go` binary. |
| **Tags → albums** | `POST /sync/copy-tags` | Reads Nextcloud **system tags** from the Nextcloud Postgres DB and mirrors them into Immich **albums** (one album per tag). |
| **Albums → tags** | `POST /immich/` | Applies nested Immich **tags** to album assets, driven by `mapping.json`. |

The two sync directions are inverse: Nextcloud tags become Immich albums; Immich albums become Immich hierarchical tags.

> **Note:** all jobs run **synchronously** — the HTTP request blocks until the job finishes and returns a status string. There is no background queue.

## Getting Started

### 1. Build the image

```bash
docker build -t immich-sync:local .
```

### 2. Download `immich-go` (required for file uploads)

`immich-go` is a separate Go binary (not a Python package). It must be downloaded and mounted into the container.

`make install` downloads it automatically to `tools/immich-go/immich-go` if missing. You can also fetch it explicitly:

```bash
make immich-go                    # latest
make immich-go VERSION=v0.108.0   # pin a release
```

Manually, per platform:

```powershell
pwsh scripts/get-immich-go.ps1 -Version latest -OutputDir tools/immich-go
```

```bash
bash scripts/get-immich-go.sh --version latest --output-dir tools/immich-go
```

If GitHub rate-limits the download, set a token first (`$env:GITHUB_TOKEN` / `export GITHUB_TOKEN=`).

The binary is mounted via `docker-compose.yml` to `/tools/immich-go` and selected with `IMMICH_GO_BIN=/tools/immich-go/immich-go`.

### 3. Prepare config

Copy the examples in `config/` and edit values:

```bash
cp config/user_config.example.json config/user_config.json
cp config/mapping.example.json config/mapping.json
```

- **`user_config.json`** — JSON **array of users**. Every job loops over all users, so one deployment can serve multiple accounts/servers. Per-user keys: `immich_url`, `immich_token`, `nextcloud_username`, `nextcloud_file_path`, `dry_run`, `whitelist_albums` (albums never deleted as "stale" during tag sync), and optional `leaf_only_tagging`.
- **`mapping.json`** — album-name → nested-tag hierarchy for the albums→tags job. Supports arbitrarily nested dicts and `[list]` leaves. Matching is case- and whitespace-insensitive.
  - **Mappings are stored in SQLite (`config/mappings.db`, override with `MAPPING_DB`).** The first time a mapping is used (by a sync or the `/ui` editor) the JSON file is imported into the database; after that the database is the source of truth and the JSON file is only kept as a backup. Edit mappings in the `/ui` editor (or import JSON through the API, below). Each tag records when it was added and last renamed/moved.
  - A user can set `mapping_file` (e.g. `"mapping-alice.json"`) to use their own mapping set instead of the shared one. The name is the set's name in the database; a JSON file of that name is imported if present.

Nextcloud DB credentials are supplied via environment variables (see below), **not** config files.

### 4. Run

```bash
docker compose up -d --build
```

The service listens on port `8000`. `make start` runs `docker compose up --build --watch`, which live-reloads on edits to `app/` and `config/`.

To run the API without Docker:

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

## Triggering jobs

All jobs are `POST` requests. `dry_run=true` simulates without writing; if omitted, each user's `dry_run` config value applies.

```bash
# File upload
curl -X POST "http://localhost:8000/sync/?dry_run=true"

# Nextcloud tags → Immich albums
curl -X POST "http://localhost:8000/sync/copy-tags?dry_run=true"

# Immich albums → hierarchical tags
curl -X POST "http://localhost:8000/immich/"

# Delete ALL Immich tags (destructive)
curl -X POST "http://localhost:8000/immich/clear?dry_run=true"

# Health
curl "http://localhost:8000/health/"
curl "http://localhost:8000/health/dependencies"   # checks immich-go availability
```

A [Bruno](https://www.usebruno.com/) collection for exercising these endpoints lives in the `SyncNextcloudImmich/` directory.

## Editing config without SFTP

Instead of editing mappings / `user_config.json` over SFTP, the service exposes a small token-protected editor.

1. Set a secret in your `.env`: `CONFIG_API_TOKEN=<a long random value>` (if unset, the config API is disabled and returns `503`).
2. Open **`http://<host>:8000/ui`** in a browser and paste the token.
   - **mapping** tab: pick a mapping set, then edit it in one of three views. **Tree** is a collapsible tree with search, add/rename/delete buttons, sorting (stored order, A–Z, newest, oldest), duplicate-name warnings and an "album name → tag" tester. **Paths** is one `Parent/Child/Leaf` path per line, for bulk edits and moving tags. **Raw JSON** is import/export in the legacy format.
   - **user_config.json** tab: a JSON textarea.

Saves are validated server-side. Mapping saves run in a single database transaction; user config must be an array with the required per-user keys and is written **atomically**, so a malformed or interrupted save can't corrupt it. The same operations are available directly (the mapping endpoints import/export plain nested JSON; tags whose path is unchanged keep their dates):

```bash
curl -H "X-Config-Token: $CONFIG_API_TOKEN" http://localhost:8000/config/mapping
curl -X PUT -H "X-Config-Token: $CONFIG_API_TOKEN" -H "Content-Type: application/json" \
  -d @config/mapping.json http://localhost:8000/config/mapping
# also: /config/mapping-file?name=<set>, /config/mapping-files, /config/user-config
# and /config/mapping-tags?name=<set> (tree with ids + dates, used by the editor)
```

> The user-config view exposes Immich API tokens. Keep `CONFIG_API_TOKEN` secret and the port off the public internet.

## Scheduling

Point any scheduler at the running container's endpoints. Example crontab (UTC assumed inside the container; set `TZ` to change):

```cron
# Albums → hierarchical tags, hourly
0 * * * * curl -fsS -X POST http://localhost:8000/immich/
# Nextcloud tags → Immich albums, daily at 02:00
0 2 * * * curl -fsS -X POST http://localhost:8000/sync/copy-tags
# File uploads, daily at 03:00
0 3 * * * curl -fsS -X POST http://localhost:8000/sync/
```

## Environment & Config

- **Immich:** `IMMICH_SERVER=https://immich.example.com`
- **immich-go:** `IMMICH_GO_BIN` (path to the binary; default `immich-go` on `PATH`)
- **Nextcloud DB:** `NEXTCLOUD_DB_HOST`, `NEXTCLOUD_DB_PORT` (default 5432), `NEXTCLOUD_DB_NAME`, `NEXTCLOUD_DB_USER`, `NEXTCLOUD_DB_PASSWORD`
- **Tag hierarchy:** `LEAF_ONLY_TAGGING=true` (default) applies only leaf mapped tags; set `false` to also apply parent mapped tags
- **Config editor:** `CONFIG_API_TOKEN` — shared secret for the `/config` endpoints and `/ui` editor; if unset, that API is disabled
- **Logging:** `LOG_LEVEL` (default `INFO`); `LOG_TO_FILE=true` also writes to `/config/*.log`
- **Performance tunables:** `IMMICH_PAGE_SIZE` (1000), `ALBUM_PARALLELISM` (8), `HTTP_POOL_SIZE` (16)
- **Container paths:** config directory `/config`, optional cache `/cache`

Copy `.env.example` to `.env` for `docker-compose.yml` variable substitution.

## Healthcheck script

`app/healthcheck.py` is a standalone script (run directly, not via the API) that verifies Immich reachability for each configured user and, if DB env vars are set, Nextcloud DB connectivity:

```bash
python app/healthcheck.py
```

## TrueNAS SCALE

- **Recommended:** deploy via Apps as a long-running service, then create CronJobs (or external cron) that `curl` the endpoints on a schedule.
- **Alternative:** deploy the Compose stack above via the Docker service.

## CI / releases

`.github/workflows/publish_image.yml` builds and pushes a Docker image to **ghcr.io**:

| Trigger | Image tag | Meaning |
| --- | --- | --- |
| Published GitHub release | `<version>` **and** `latest` | The newest released build |
| Push to `main` | `edge` | Unreleased tip of `main` |

So `ghcr.io/quincyjh/syncnextcloudimmich:latest` always resolves to the most recent release — pin a `<version>` tag only when you need to stay on a specific build. Use `:edge` to track `main`.

### Cutting a release

A versioned image is only built when a GitHub **release is published** (the underlying action reads the version from the release event). `scripts/release.ps1` does the whole dance:

Authenticate once, either way — the script prefers `gh` and falls back to the token:

```powershell
winget install --id GitHub.cli   # then, once:  gh auth login
# ...or, without gh:
$env:GITHUB_TOKEN = "<PAT with repo scope>"   # or GH_TOKEN
```

```powershell
./scripts/release.ps1 -DryRun    # show what would happen, change nothing
./scripts/release.ps1            # tag + push + publish the release
```

It picks the next `YYYY.MM.DD.N` version by scanning existing tags (second release today becomes `.2`), or takes `-Version 2026.09.17.3` to override. Before touching anything it verifies the working tree is clean and that `HEAD` is already pushed to `origin/main`, so a release can never point at code the remote doesn't have. Via make:

```bash
make release-dry                                # preview
make release                                    # cut it
make release RELEASE_VERSION=2026.09.17.2       # explicit version
```

Flags: `-AllowDirty` (tag HEAD despite uncommitted changes), `-MoveLatestTag` (also force-move a git tag named `latest` — cosmetic only; the *image* `latest` tag comes from the release, not from this git tag), `-Remote` / `-Branch`.

## Notes

- `sync_service.copy_nextcloud_tags_to_immich` uses **direct Postgres access** to Nextcloud (no `docker exec`, no Nextcloud API). Ensure network connectivity and valid credentials, and that the schema matches Nextcloud's `oc_systemtag*` / `oc_filecache` / `oc_storages` tables.
- Asset matching maps Nextcloud files to Immich assets by checksum → (filename, size) → unique filename.
- Logs are written to stdout.

### Windows local dev

```
install git
install chocolatey
install pipenv
ensure C:\Program Files\Git\bin is on PATH
make install
make start
```
