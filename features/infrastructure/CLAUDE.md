# Infrastructure — CLAUDE

## Docker Gotchas

- **Always use a venv in Python Docker images**: Install into `/venv` to avoid the pip-root-user warning and follow official Docker best practice. Pattern used in both `Dockerfile.prod` and `backend/Dockerfile`:
  ```dockerfile
  RUN python -m venv /venv
  ENV PATH="/venv/bin:$PATH"
  RUN pip install --no-cache-dir -e "."
  ```
  `/venv` is created as root but is world-readable, so `appuser` can execute from it at runtime.

- **Proxy in Docker Compose**: frontend proxies to `http://backend:8000`, not `localhost`.
- **Volumes**: Mount `src/` for hot reload. Use anonymous volumes for `node_modules`:
  ```yaml
  volumes:
    - ./frontend/src:/app/src
    - /app/node_modules
  ```
- **SQLite on named volume**: DB file must be on `backend_data:/data`, not container fs.
- **Production**: FastAPI serves React build as static files. No separate frontend
  container. No CORS needed.

## Env Vars

```
GARMINCOACH_SECRET_KEY   # master encryption key (32+ random chars)
JWT_SECRET               # JWT signing key (separate from above)
DATABASE_URL             # sqlite+aiosqlite:////data/garmincoach.db  ← aiosqlite driver required
ENVIRONMENT              # development | production
CORS_ORIGINS             # read by Settings.cors_origins (list[str])
GARMIN_TOKENS_DIR        # /data/garmin-tokens
```

> **Note:** CORS is configured in `create_app()` via `CORSMiddleware` (not Nginx). Origins come from
> `src/core/config.py` `Settings.cors_origins` (default: localhost:5173 and localhost:3000).

## Database Schema Migrations

### How it works (as of 2026-03-11)

Alembic is the **sole schema authority** for production. `Dockerfile.prod` CMD:

```
alembic upgrade head && uvicorn src.api.app:app ...
```

- On first deploy (empty DB): alembic creates all 7 tables via the initial migration
- On subsequent deploys: alembic applies any new migration files, then uvicorn starts
- `alembic` must be in **main** `[project.dependencies]` — not dev-only — so it's installed in the prod image

### Schema change workflow

```bash
# 1. Modify the SQLModel in src/
# 2. Generate migration (run inside container or with empty-DB test image)
docker compose exec backend alembic revision --autogenerate -m "describe change"
# 3. IMPORTANT: add 'import sqlmodel' to the generated file if it uses AutoString
#    Alembic autogenerate omits this import — migration will NameError without it
# 4. Review the generated file in backend/alembic/versions/
# 5. Apply locally
docker compose exec backend alembic upgrade head
# 6. Commit the migration file with the model change
# 7. Next deploy applies it automatically (alembic runs before uvicorn)
```

### Local DB state

The local Docker-volume DB (`backend_data:/data/garmincoach.db`) was stamped at head after manual `ALTER TABLE` statements were run during the auth feature. It is in sync with the current schema.

---

## Render Deployment Notes

- **Hybrid Mini PC + Cloudflare Worker Failover (added 2026-10-21, updated 2026-12-09)**:
  - Production traffic enters via the Cloudflare Worker (`deploy/cloudflare-worker/worker.mjs`), which routes to the home Windows 11 Mini PC (`deploy/minipc/docker-compose.minipc.yml`) via Cloudflare Quick Tunnel (`*.trycloudflare.com`) for 0s cold start + residential IP for Garmin Connect, and automatically fails over to Render (`https://my-garmin-coach.onrender.com`) on timeout/5xx/version mismatch while warming Render in the background every 5 minutes.
  - **Self-healing Quick Tunnel & Remote Heartbeat**: `deploy/minipc/registrar.py` polls every 15s on startup/recovery and every 10m once healthy. If `cloudflared_tunnel_ha_connections` is `0` (or no tunnel URL is assigned) for 3 consecutive ticks while `app` and Cloudflare are reachable, it restarts `cloudflared` via `/var/run/docker.sock` (90s cooldown). It also posts sanitized health state to `POST /__minipc/heartbeat` (on state change + every 10m), surfaced on `GET /__minipc/status`.
  - **Deploy only via `/release`**: `.github/workflows/release.yml` deploys both the Docker stack (Render + `ghcr.io`) and the Cloudflare Worker (`npx --yes wrangler@<pinned> deploy` when `CLOUDFLARE_API_TOKEN` is set — keep wrangler pinned; the step runs with the Cloudflare token). Do not deploy Worker/production changes ad-hoc outside `/release`.
  - **Render is the sole owner of DB migrations (`alembic upgrade head`)**: Both Mini PC and Render connect to the same Neon PostgreSQL DB, but `deploy/minipc/docker-compose.minipc.yml` overrides `command` to run `uvicorn` directly without `alembic upgrade head`. Never run `alembic upgrade head` on the Mini PC startup path.
  - **Release order: Mini PC never runs a release before Render has migrated (fixed 2026-12-21)**: the `deploy` job in `release.yml` pushes only `ghcr.io/noaraz/my-garmin-coach:<tag>`, fires the Render deploy hook, then polls `https://my-garmin-coach.onrender.com/api/v1/health` (every 20s, up to 20 min) until `version` equals the tag without `v`. Render's CMD is `alembic upgrade head && uvicorn`, and Render only switches traffic after the health check passes, so a match proves Neon is migrated. Only then does it push `:latest`, deploy the Worker, and `POST /__minipc/release`. Why: Watchtower pulls `:latest` on a registrar trigger **and** hourly, so pushing `:latest` early could put new code on the Mini PC against an unmigrated schema. If the wait times out (failed migration, Render build stuck), the job fails with `:latest`, the Worker and `EXPECTED_VERSION` unchanged — fix Render, then re-run the failed `deploy` job. The Worker deploys after the wait so routing changes ship only with a release that actually went live. Old code still runs against the new schema for a short while (old Render instance while migrating, Mini PC until it pulls), so migrations must stay backward-compatible with the previous release (expand → contract across two releases).
  - **Post-deploy verification (added 2026-12-21)**: `release.yml`'s last job `verify` calls the reusable `.github/workflows/verify-deploy.yml` (`workflow_call` + `workflow_dispatch`, `secrets: inherit`). It checks Render health = version, the Worker's public `GET /__minipc/status` `expected_version` = version, then polls the Worker's `/api/v1/health` (30s, up to 20 min) until `X-Served-By: minipc` and version match, then that `/` returns the app shell (`id="root"`). A separate job, so a slow/offline Mini PC fails `verify` (email) without marking `deploy` failed. Right after a release the Worker answers `render-fallback` for ~1–2 min while Watchtower restarts the app — expected. Login is not checked (Google OAuth).
  - **Version-aware routing (`X-App-Version`)**: `Dockerfile.prod` writes `frontend/package.json` version to `/app/static/VERSION`. Both `/api/v1/health` and the `X-App-Version` response header strip any leading `v`. If the Mini PC's `X-App-Version` does not match KV `EXPECTED_VERSION`, the Cloudflare Worker serves from Render until `registrar.py` triggers Watchtower to pull the new `ghcr.io/noaraz/my-garmin-coach:latest` image.
  - **Watchtower selects by label, never by name (fixed 2026-12-14)**: Compose names the container `garmincoach-app-1`, so the old positional name filter `app` matched nothing (`Scanned=0` in every Watchtower log) and the Mini PC never auto-updated — every release fell back to Render until a manual pull. The `app` service carries `com.centurylinklabs.watchtower.enable=true` and Watchtower runs with `--label-enable`. Healthy check: `docker logs garmincoach-watchtower-1` shows `Scanned=1`.
  - **Docker Desktop needs an interactive Windows session of the user that owns it**: an SSH session doesn't count (`docker desktop start` over SSH silently does nothing). If the Mini PC reboots and Windows signs back in to a different account, the whole stack stays down until someone signs in (switch user, no sign-out needed) to the Docker Desktop user. Windows Update auto-reboots are disabled while anyone is signed in (`NoAutoRebootWithLoggedOnUsers=1` under `HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU`); power cuts still need a manual sign-in. A stale heartbeat (`online:false` on `GET /__minipc/status`) is the symptom.
  - **Applying compose changes / manual pull over SSH** (Mini PC OpenSSH default shell is cmd.exe): re-`scp` `deploy/minipc/docker-compose.minipc.yml` to `C:\garmincoach\`, then `up -d` (recreates only changed services). Docker's credential helper is renamed to `.bak` on the Mini PC, so set `DOCKER_CONFIG=C:\garmincoach\.docker` first: `ssh minipc "set DOCKER_CONFIG=C:\garmincoach\.docker&& cd /d C:\garmincoach && docker compose -f docker-compose.minipc.yml pull app && docker compose -f docker-compose.minipc.yml up -d"`. `deploy/minipc/README.md` covers first-time install only.
  - **Writes are never replayed on Render after the Mini PC may have applied them (fixed 2026-12-14)**: writes (`POST`/`PUT`/`PATCH`/`DELETE`) get the 30s timeout (`primaryTimeoutMs`), return `504` (`X-Served-By: minipc-timeout`) on timeout, and keep the Mini PC's response on version mismatch (`X-Served-By: minipc-stale`). Writes go straight to Render when the KV heartbeat shows a stale `local_version` or `app_healthy: false`. Writes still fail over on a Mini PC **5xx** (tunnel-down 530/1033, or a rolled-back 500 — the app did not apply it) and on connection errors. `GET`/`HEAD`/`OPTIONS` keep the 2.5s timeout and always fail over. Why: replaying `POST /auth/refresh` reused an already-rotated refresh token → theft detection → every session revoked.
  - Full design spec: [`docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md`](../../docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md).
- **Cold-start / hosting options**: Render free tier scales to zero after 15 min idle
  (~50s wake). Full comparison of $0 fixes (keep-alive warmer, Google Cloud Run, Oracle
  Always Free) with free-tier math, previews, and URL tradeoffs — and the standing
  recommendation — is in
  [`docs/decisions/2026-06-21-hosting-cold-start-comparison.md`](../../docs/decisions/2026-06-21-hosting-cold-start-comparison.md).
  Read it before changing hosting platform or adding a warmer.
- **Render Shell**: Not available on the free plan. Use the "Events" tab in the Render
  dashboard to inspect build and deploy logs. To exec into a running container, upgrade
  to a paid plan.
- **autoDeploy: false**: Render does not deploy on every push. Trigger deploys manually
  via the Render dashboard or use the `/release` workflow (tags + deploy hook).
- **Docker build stage**: The `frontend-build` stage in `Dockerfile.prod` must set
  `ENV NODE_ENV=development` before `npm ci`, otherwise Docker may skip `devDependencies`
  (which includes `vite` and `tsc`), causing a silent build failure where `/app/static`
  is never created and FastAPI serves 404 for all SPA routes.

---

## Neon PostgreSQL — Production DB (added 2026-03-18)

### Why Neon

Render free tier has no persistent disk. SQLite at `/data/garmincoach.db` is wiped on every
container restart (inactivity spin-down or redeployment). Neon was chosen over Supabase because
Supabase pauses projects after 7 days of inactivity (requires a manual click to restore — unusable
for a personal tool used weekly). Neon scales to zero after 5 min idle but restores transparently
on the next query (cold start ~1s, invisible to users).

### DATABASE_URL split: SQLite (dev) vs PostgreSQL (prod)

```
Dev  (docker-compose.yml):     DATABASE_URL=sqlite+aiosqlite:////data/garmincoach.db   ← default
Prod (Render env dashboard):   DATABASE_URL=postgresql+asyncpg://user:pass@host.neon.tech/db?ssl=require
```

`?ssl=require` is mandatory — Neon requires TLS.

### Alembic URL stripping (`alembic/env.py`)

Alembic uses a synchronous driver (`psycopg2` for PostgreSQL, `sqlite3` for SQLite). Strip the
async driver suffix before passing to alembic, and also convert the SSL param:

```python
_db_url = os.environ.get("DATABASE_URL", "sqlite:////data/garmincoach.db")
_sync_url = _db_url.replace("+aiosqlite", "").replace("+asyncpg", "")
# asyncpg uses ?ssl=require; psycopg2 uses ?sslmode=require
_sync_url = _sync_url.replace("ssl=require", "sslmode=require")
```

Both `asyncpg` and `psycopg2-binary` must be in `[project.dependencies]`:
- `asyncpg` — used by SQLAlchemy async engine at runtime
- `psycopg2-binary` — used by alembic's synchronous migration engine

`render_as_batch` is required for SQLite ALTER COLUMN but must be off for PostgreSQL (it causes
unnecessary wrapping). Set it conditionally:

```python
_is_sqlite = _sync_url.startswith("sqlite")
context.configure(
    ...,
    render_as_batch=_is_sqlite,
)
```

### Running integration tests against PostgreSQL

The integration test fixture in `tests/integration/conftest.py` accepts `TEST_DATABASE_URL`:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host.neon.tech/testdb?ssl=require \
  pytest tests/integration/ -v
```

Default (no env var) = SQLite in-memory, unchanged.

### Provisioning a Neon project

1. neon.com → free account (no credit card)
2. New project → region closest to Render service (e.g. `us-east-1`)
3. Connection string → "Connection pooling" OFF → copy `postgresql://...` URL
4. Prepend `+asyncpg`: `postgresql+asyncpg://user:pass@host.neon.tech/db?ssl=require`
5. Render dashboard → backend service → Environment → `DATABASE_URL` = the URL above
6. Never commit this URL to `render.yaml` or any tracked file

---

## Render Preview Environments (added 2026-03-20)

- **Preview env vars are separate** from the main Render service — they don't auto-inherit updates. Set `DATABASE_URL`, `GARMINCOACH_SECRET_KEY`, `GOOGLE_CLIENT_ID` independently in Render dashboard → service → "Preview Environments" settings
- **`DATABASE_URL` must use `+asyncpg`** driver: `postgresql+asyncpg://...`. Plain `postgresql://...` causes `psycopg2 is not async` crash at startup
- **Deployment status via GitHub API**: `gh api repos/noaraz/my-garmin-coach/deployments` → get latest deployment ID → check `statuses` endpoint for `state`, `environment_url`, `log_url`

## Preview DB Isolation (added 2026-04-19)

**Workflow**: `.github/workflows/preview-db-isolation.yml`

Each PR gets its own isolated Neon branch — a copy-on-write snapshot of prod created when
the PR opens and deleted when it closes. Uses the official Neon GitHub Actions.
Migrations run on the branch, never on prod.

### One-time setup (already done)

1. **neon.tech** → Account Settings → API Keys → `NEON_API_KEY` ✅
2. **neon.tech** → project Settings → project ID → `NEON_PROJECT_ID` ✅
3. **render.com** → Account Settings → API Keys → `RENDER_API_KEY` ✅
4. All three set as GitHub Actions secrets ✅
5. **render.yaml** → `previews.generation: manual` — Render creates a preview service per PR ✅

### How it works

```
PR opened/pushed → job: setup-preview-db  (.github/workflows/preview-db-isolation.yml)
    1. neondatabase/create-branch-action@v5  → creates branch preview/pr-{NUMBER}
                                               outputs db_url_with_pooler
    2. Convert URL: postgresql:// → postgresql+asyncpg://, sslmode= → ssl=
    3. Poll Render API until preview service appears (up to 5 min)
    4. Cancel any in-progress Render deploy (best-effort, avoids race condition)
    5. PUT new DATABASE_URL onto the Render preview service
    6. POST /deploys → trigger a fresh build with the correct DATABASE_URL

Render container starts → alembic upgrade head → runs on preview/pr-{NUMBER} only

PR closed/merged → job: cleanup-preview-db  (.github/workflows/preview-db-isolation.yml)
    1. neondatabase/delete-branch-action@v3  → deletes branch preview/pr-{NUMBER}
```

### Gotchas

- **Each PR gets a fresh branch from prod** — no stale data, no shared state between PRs.
- **Branch auto-deleted on PR close** — no manual cleanup needed. Up to 10 branches on free tier; fine for a solo project.
- **Race condition mitigated by cancel step** — workflow cancels any in-progress Render deploy before updating `DATABASE_URL` and triggering a clean redeploy. `continue-on-error: true` so a failed cancel doesn't block the workflow.
- **URL format conversion** — Neon outputs `postgresql://...?sslmode=require`; asyncpg needs `postgresql+asyncpg://...?ssl=require`. Converted via `sed` in the workflow.
- **Render PUT env-vars replaces all vars** — workflow GETs the full list, updates only `DATABASE_URL`, PUTs the full list back. Preserves `JWT_SECRET`, `GARMINCOACH_SECRET_KEY`, etc.
- **Preview service lookup** — matches on `branch == PR head branch name`. Polls every 15s for up to 5 min waiting for Render to create the service.
- **Neon action v5 output name** — the action outputs `db_url_with_pooler` (NOT `db_url_pooled`). Input key for the DB role is `username` (NOT `role`).
- **`NEON_PROJECT_ID` must be a GitHub Secret** — not a variable. The workflow uses `secrets.NEON_PROJECT_ID`; if set as a GitHub Variable it silently expands to empty string.
- **`delete-branch-action@v3` silently fails with slash branch names** — `preview/pr-N` is not reliably resolved by the action. Use the Neon API directly: list branches to get `branch_id`, then `DELETE /branches/{id}`. The workflow does this.
- **`::add-mask::` required before writing DATABASE_URL to `$GITHUB_OUTPUT`** — GitHub Actions does not auto-mask output values. Always `echo "::add-mask::$URL"` before `echo "url=$URL" >> $GITHUB_OUTPUT` to prevent credentials appearing in logs.
- **Workflow only runs for `[Render Preview]` PRs** — `render.yaml` has `previews: generation: manual`; Render only creates preview services for PRs with `[Render Preview]` in the title. Both jobs have `if: contains(github.event.pull_request.title, '[Render Preview]')`. Adding the token to a PR title re-fires the workflow via the `edited` trigger.
- **`op.batch_alter_table` is safe on PostgreSQL (corrected 2026-12-21)** — 8 migrations use it (latest `i4c5d6e7f890`). With the default `recreate="auto"`, Alembic only does the SQLite copy-and-move on SQLite; on PostgreSQL each op renders to a plain `ALTER TABLE ... ADD/DROP COLUMN` (verified: `DATABASE_URL=postgresql+asyncpg://u:p@localhost/db alembic upgrade g2a3b4c5d678:head --sql` shows no `_alembic_tmp_*` table). Never pass `recreate="always"`. A `DuplicateColumn` on a preview Neon branch means the branch already has the column but its `alembic_version` is behind (e.g. forked from a DB where the migration ran under a different revision ID) — fix the stamp, not the migration style. Note `f1a2b3c4d567` is a data migration and cannot render offline (`--sql`), so start `--sql` ranges after it.
- **`DATABASE_URL` is NOT set in `render.yaml`** — it must be set manually in the Render dashboard for the main service (prod). Preview services get it injected by the workflow automatically. Never commit Neon credentials to `render.yaml`.

### Official documentation

| Resource | URL |
|---|---|
| `neondatabase/create-branch-action` repo | https://github.com/neondatabase/create-branch-action |
| `neondatabase/delete-branch-action` repo | https://github.com/neondatabase/delete-branch-action |
| Neon: Branching with GitHub Actions | https://neon.tech/docs/guides/branching-github-actions |
| Neon: Preview environments guide | https://neon.tech/docs/guides/preview-branches-github |

**`create-branch-action@v5` outputs** (full list):

| Output | Description |
|---|---|
| `db_url` | Direct connection string (no pooler) |
| `db_url_with_pooler` | Connection string via PgBouncer — use this for app connections |
| `host` | Branch host |
| `host_with_pooler` | Branch host with pooling |
| `branch_id` | Branch ID — pass to `delete-branch-action` via `branch` input |
| `password` | Password for the role specified in `username` |

**`create-branch-action@v5` inputs** (key ones):

| Input | Required | Notes |
|---|---|---|
| `project_id` | yes | Neon project ID |
| `api_key` | yes | Neon API key |
| `branch_name` | no | e.g. `preview/pr-{NUMBER}` |
| `username` | yes | DB role name (was `role` in older versions — causes warning if wrong) |
| `database` | no | Defaults to `neondb` |
| `parent` | no | Parent branch name/ID (defaults to primary/main) |

---

## FastAPI Static File Mount (Production)

`StaticFiles(html=True)` does NOT do SPA fallback — it returns 404 for paths like `/login`
that don't exist as files. Use a catch-all route instead:

```python
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

static_dir = Path(__file__).parent.parent.parent / "static"
if static_dir.exists():
    # Serve hashed JS/CSS assets
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

    # Catch-all: serve exact static file or fall back to index.html (SPA routing)
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str) -> FileResponse:
        file = static_dir / full_path
        if file.is_file():
            return FileResponse(file)
        return FileResponse(static_dir / "index.html")
```
