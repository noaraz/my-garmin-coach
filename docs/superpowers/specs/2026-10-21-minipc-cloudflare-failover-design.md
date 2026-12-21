# Mini PC Primary Hosting + Cloudflare Worker Failover to Render — Design Spec

**Date:** 2026-10-21
**Status:** Draft — Pending Review
**Related Decision Doc:** `docs/decisions/2026-06-21-hosting-cold-start-comparison.md`

---

## 1. Goal & Problem Statement

Render's free-tier web service spins down after 15 minutes of inactivity and takes ~50 seconds to wake up. Because GarminCoach serves both the React SPA and FastAPI backend from a single container, this cold start blocks the entire application on first open.

Now that a home Mini PC (**GMKtec NucBox G10** running Windows 11) is available, we want to:
1. Run GarminCoach on the Mini PC as the **primary** production server (0s cold start, plus home residential IP for Garmin Connect requests).
2. Keep **Render Free Tier** as an **automatic hot/warm fallback** whenever the Mini PC is turned off, asleep, unreachable, or temporarily running an older release version.
3. Keep **PR Preview environments on Render** (with per-PR Neon branches) untouched.
4. Keep the **total monthly cost at $0/month** without requiring a purchased custom domain (while making it trivial to attach a custom domain later).
5. Ensure the Mini PC setup is **100% invisible and resource-capped** on Windows so it never interferes with a child using the PC for schoolwork.
6. Deploy to **both Render and the Mini PC** automatically as part of the existing `/release` workflow, with **Render as the sole owner of database migrations**.

---

## 2. High-Level Architecture

```
Browser / Mobile PWA
   │
   ▼  https://garmincoach.<handle>.workers.dev
┌──────────────────────────────────────────────────────────────────────┐
│  Cloudflare Worker (Free Edge Router + Workers KV)                   │
│  • Reads MINIPC_TUNNEL_URL and EXPECTED_VERSION from Workers KV      │
│  • Tries Mini PC first (2.5s connect/header timeout)                 │
│  • Checks Mini PC response header X-App-Version == EXPECTED_VERSION  │
│  • In background (ctx.waitUntil): pings Render /api/v1/health        │
│    at most once every 5 min during active use ("hot standby")        │
│  • If Mini PC is offline OR version mismatch → routes to Render      │
└──────────────────┬───────────────────────────────────┬───────────────┘
                   │ Primary (PC ON & version current) │ Fallback (PC OFF or updating)
                   ▼                                   ▼
┌────────────────────────────────────────┐   ┌─────────────────────────────────┐
│  GMKtec NucBox G10 (Windows 11)        │   │  Render Free Tier               │
│  Docker Compose (WSL2 capped at 1GB):  │   │  garmincoach.onrender.com       │
│  • cloudflared (Quick Tunnel)          │   │  • Runs alembic upgrade head    │
│  • registrar (pushes tunnel URL to KV) │   │    + uvicorn on startup         │
│  • app (uvicorn only — NO migrations)  │   │  • Sleeps at 0 hrs when idle    │
│  • watchtower (pulls ghcr.io image)    │   └────────────────┬────────────────┘
└──────────────────┬─────────────────────┘                    │
                   │                                          │
                   └────────────────────┐    ┌────────────────┘
                                        ▼    ▼
                              ┌────────────────────────┐
                              │  Neon PostgreSQL (DB)  │
                              │  (Shared production)   │
                              └────────────────────────┘
```

---

## 3. Component Design

### 3.1 Backend Version Header & Health Endpoint (`backend/src/api/app.py`, `Dockerfile.prod`)

To ensure the Cloudflare Worker never routes traffic to a stale Mini PC container after a new release (especially when a database migration has run on Neon):

1. **`Dockerfile.prod`:**
   - During Stage 1 (`frontend-build`), extract the version from `frontend/package.json` (`node -p "require('./package.json').version" > /frontend/dist/VERSION`).
   - Since Stage 2 copies `/frontend/dist` to `./static`, the version file is automatically available at `/app/static/VERSION` in both Render builds and GitHub Actions `ghcr.io` builds with zero extra build arguments required.
2. **`backend/src/core/config.py` & `backend/src/api/app.py`:**
   - Expose `app_version: str` in `Settings` (reads `/app/static/VERSION` if present, falling back to `APP_VERSION` env var or `"dev"`).
   - `SecurityHeadersMiddleware` adds `X-App-Version: <settings.app_version>` to every HTTP response.
   - `GET /api/v1/health` returns `{"status": "ok", "version": settings.app_version}`.

### 3.2 Cloudflare Worker & KV Failover Router (`deploy/cloudflare-worker/`)

Deployed to Cloudflare Workers Free Tier (`https://garmincoach.<handle>.workers.dev`) with one bound Workers KV namespace (`GARMINCOACH_KV`).

#### KV Keys
| Key | Value | Updated By |
|-----|-------|------------|
| `MINIPC_TUNNEL_URL` | Current `https://<random>.trycloudflare.com` URL | Mini PC `registrar` container on boot / tunnel reconnect |
| `EXPECTED_VERSION` | Latest released version (e.g., `1.8.6`) | GitHub Actions `release.yml` on deploy |
| `LAST_RENDER_PING_MS` | Epoch ms of last background ping to Render | Worker `ctx.waitUntil` |

#### Worker Environment Secrets
- `MINIPC_SYNC_SECRET`: Shared secret authenticating `PUT /__minipc/register` and `POST /__minipc/release`.
- `RENDER_ORIGIN`: `https://garmincoach.onrender.com` (default var in `wrangler.toml`).

#### Control Endpoints on the Worker
1. **`PUT /__minipc/register`** (Header: `Authorization: Bearer <MINIPC_SYNC_SECRET>`)
   - Body: `{"tunnel_url": "https://abc-def.trycloudflare.com"}`
   - Validates URL matches `^https://[a-z0-9-]+\.trycloudflare\.com$`, stores `MINIPC_TUNNEL_URL` in KV, returns `200 OK`.
2. **`POST /__minipc/release`** (Header: `Authorization: Bearer <MINIPC_SYNC_SECRET>`)
   - Body: `{"version": "1.8.6"}` (leading `v` stripped automatically if passed as `v1.8.6`).
   - Stores `EXPECTED_VERSION` in KV and returns `200 OK`.
3. **`GET /__minipc/status`**
   - Returns JSON diagnostics (`{"minipc_configured": true, "expected_version": "1.8.6"}` — without leaking the raw tunnel URL or secrets) used by both `/release` verification and the Mini PC `registrar` sidecar.

#### Request Routing & Failover Flow (`/*`)
For every normal request:
1. **Background Render Hot-Standby Ping (`ctx.waitUntil`):**
   - For non-asset requests (or throttled to once every 5 minutes via an in-memory/KV timestamp), asynchronously fetch `https://garmincoach.onrender.com/api/v1/health`.
   - This wakes Render silently in the background when a user session starts on the Mini PC so mid-session failover has 0s cold start, while using 0 Render hours when the app is not in use.
2. **Primary Attempt (Mini PC):**
   - Look up `MINIPC_TUNNEL_URL` and `EXPECTED_VERSION` from KV.
   - If `MINIPC_TUNNEL_URL` exists, forward the request to `MINIPC_TUNNEL_URL` with:
     - **2.5-second timeout** for initial connection/response headers on standard requests (30s for `/api/v1/sync/*` and `/api/v1/calendar/activities/export` once Mini PC is known healthy).
     - Forwarded cookies, headers (with `Host` stripped so `fetch` uses the target origin's hostname and `X-Forwarded-Host` set to the Worker's hostname), and buffered body.
   - **Success criteria:**
     - Response status is `< 500` (not `502`/`503`/`504`/`530` Cloudflare tunnel errors), **AND**
     - If `EXPECTED_VERSION` is set in KV, the response header `X-App-Version` matches `EXPECTED_VERSION`.
   - **If version mismatch (`X-App-Version != EXPECTED_VERSION`):**
     - Fall through to Render for the current request so the user never hits stale code or a mismatched DB schema while the Mini PC's `registrar` sidecar triggers Watchtower to pull the new image.
   - If valid, return the Mini PC response with header `X-Served-By: minipc`.
3. **Fallback Attempt (Render):**
   - If the Mini PC timed out, returned a 5xx/530 tunnel error, or had a version mismatch, forward the request to `https://garmincoach.onrender.com`.
   - Return Render's response with header `X-Served-By: render-fallback`.

#### Upgrading to a Custom Domain Later
- Attach custom domain in Cloudflare Dashboard → Workers → Custom Domains.
- Add the new domain to `CORS_ORIGINS` and Google OAuth Authorized JavaScript Origins.
- Zero changes to application code.

---

### 3.3 Database Migration Ownership (Render Only)

Because Neon PostgreSQL is shared between Render and the Mini PC, **only Render is permitted to run `alembic upgrade head` in production**:

1. **Render (`Dockerfile.prod` default `CMD`):**
   - Continues running `sh -c "alembic upgrade head && uvicorn src.api.app:app --host 0.0.0.0 --port 8000"`.
   - Keeps Render production and Render PR Previews working identically to today.
   - No changes to `backend/alembic/env.py`.
2. **Mini PC (`deploy/minipc/docker-compose.minipc.yml`):**
   - Overrides the container command to:
     `command: ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]`
   - The Mini PC never executes `alembic upgrade head`.
3. **Protection during schema upgrades:**
   - During `/release`, `:latest` and `EXPECTED_VERSION` only move after Render reports the new version on `/api/v1/health` (i.e. after `alembic upgrade head` succeeded on Neon), so **new** Mini PC code never runs against an unmigrated schema — Watchtower's hourly poll of `:latest` cannot get ahead of the migration. Until the Mini PC pulls the new image and reports the matching `X-App-Version`, the Worker routes traffic to Render.
   - The reverse window remains: the old Mini PC (and the old Render instance while Render migrates) runs the previous release against the new schema for a few minutes. Migrations must therefore stay backward-compatible with the previous release (expand → contract across two releases).

---

### 3.4 Mini PC Docker Stack (`deploy/minipc/`)

Located in `deploy/minipc/`:
- **`docker-compose.minipc.yml`** — 4 lightweight services with `restart: unless-stopped`:
  1. **`app` (`ghcr.io/noaraz/my-garmin-coach:latest`):**
     - Uses `.env.prod` (same `DATABASE_URL`, `JWT_SECRET`, `GARMINCOACH_SECRET_KEY`, `GOOGLE_CLIENT_ID`, and `CORS_ORIGINS` including the `*.workers.dev` URL).
     - Overrides `command` to run `uvicorn` directly without Alembic migrations.
     - Exposes port `8000` on the internal Docker network only (no Windows host port required, avoiding Windows Firewall prompts).
  2. **`cloudflared` (`cloudflare/cloudflared:latest`):**
     - Runs `tunnel --no-autoupdate --metrics 0.0.0.0:2000 --url http://app:8000`.
  3. **`registrar` (`python:3.11-slim` running `deploy/minipc/registrar.py`):**
     - Polls `http://cloudflared:2000/metrics` every 15 seconds to read the active `https://*.trycloudflare.com` hostname.
     - Whenever the tunnel URL initializes or changes (e.g., on boot or after Windows wakes from sleep), sends `PUT /__minipc/register` to the Cloudflare Worker.
     - Also checks the Worker's `/__minipc/status` every 60 seconds: if `EXPECTED_VERSION` differs from `http://app:8000/api/v1/health`'s `version`, immediately calls `http://watchtower:8080/v1/update` to trigger an instant image pull and restart.
  4. **`watchtower` (`containrrr/watchtower:latest`):**
     - Configured with `--http-api-update --http-api-periodic-polls --interval 3600 --cleanup --label-enable`; only `app` carries the `com.centurylinklabs.watchtower.enable=true` label. (Originally `--cleanup app`, a container-name filter that never matched Compose's `garmincoach-app-1` name; fixed in #124.)
     - Checks `ghcr.io/noaraz/my-garmin-coach:latest` hourly, on startup, and immediately whenever `registrar` triggers `/v1/update`.

---

### 3.5 Release Pipeline & `/release` Skill Integration

#### 1. `.github/workflows/release.yml`
Extend the `deploy` job (which runs after the manual `production` environment approval gate):
1. **Log in to GitHub Container Registry (`ghcr.io`)** using `GITHUB_TOKEN` (`packages: write` permission).
2. **Build and push `Dockerfile.prod`** with build arg `GOOGLE_CLIENT_ID=${{ secrets.GOOGLE_CLIENT_ID }}`:
   - Tag pushed now: `ghcr.io/noaraz/my-garmin-coach:${{ github.ref_name }}` **only** — not `:latest` yet (Watchtower polls `:latest` hourly).
   - (`Dockerfile.prod` automatically extracts the release version from `frontend/package.json` into `/app/static/VERSION`, so both Render builds and `ghcr.io` builds bake in the exact version without extra build args.)
3. **Trigger Render Deploy Hook** (`RENDER_DEPLOY_HOOK_URL`) — Render builds the release, runs `alembic upgrade head` on Neon, then starts uvicorn.
4. **Wait for Render** — poll `https://my-garmin-coach.onrender.com/api/v1/health` every 20s (max 20 min) until `version` equals the tag without `v`. Render switches traffic only after the new instance passes its health check, so a match proves the migration finished. On timeout the job fails and nothing below runs.
5. **Push `:latest`** (retag of the already-built image).
6. **Deploy the Cloudflare Worker** (`wrangler`, pinned). After the wait so a release that never goes live never changes routing either; before `EXPECTED_VERSION` moves, the Worker keeps routing to the (old-version) Mini PC exactly as before.
7. **Notify Cloudflare Worker (`POST /__minipc/release`)** using `CLOUDFLARE_WORKER_URL` and `MINIPC_SYNC_SECRET` — sets `EXPECTED_VERSION` to the release version so the Mini PC updates via `registrar`/`watchtower` (and the Worker falls back to Render until the Mini PC reports the new version).

#### 2. `.claude/commands/release.md` & `RELEASING.md`
Update the `/release` skill:
- **Step 6 (Pre-release checklist):** Verify `RENDER_DEPLOY_HOOK_URL`, `CLOUDFLARE_WORKER_URL`, and `MINIPC_SYNC_SECRET` secrets exist in GitHub Actions.
- **Step 10 & 11 (Post-deploy verification):**
  - Verify `https://garmincoach.onrender.com/api/v1/health` returns `"version": "<VERSION>"`.
  - Verify `https://garmincoach.<handle>.workers.dev/api/v1/health` returns `"version": "<VERSION>"` and inspect `X-Served-By` (`minipc` if PC is on, `render-fallback` if PC is off).

---

### 3.6 Mini PC Windows Setup & Remote SSH Guide (`deploy/minipc/README.md` & `setup-windows.ps1`)

Because the GMKtec NucBox G10 is also used by a child for schoolwork, and because the hands-on Mini PC provisioning will be done in a dedicated follow-up session via SSH from the Mac:

1. **Step 1 (On the Mini PC — 2 minutes): Enable Windows OpenSSH Server**
   - Document exact PowerShell (Admin) commands to:
     - Install and start Windows `sshd` service (`Start-Service sshd; Set-Service -Name sshd -StartupType 'Automatic'`).
     - Open port 22 on the Private (home LAN/Mesh) firewall profile.
     - Print the Mini PC's local IP address (`ipconfig`) and Windows username so the Mac can connect via `ssh <user>@<ip>`.
2. **Step 2 (Run remotely via SSH from Mac in the setup session): `setup-windows.ps1`**
   - Writes `%USERPROFILE%\.wslconfig` with:
     ```ini
     [wsl2]
     memory=1GB
     processors=2
     swap=0
     ```
   - Installs WSL2 + Docker (or configures Docker to start headless on Windows boot via a Scheduled Task `GarminCoach-Docker` with `Run whether user is logged on or not` and no GUI window).
   - Places `.env.prod` and `docker-compose.minipc.yml` in `C:\garmincoach` and starts `docker compose -f docker-compose.minipc.yml up -d`.

---

## 4. Error Handling & Edge Cases

| Scenario | Behavior |
|----------|----------|
| **Mini PC is powered off or asleep** | Worker's 2.5s timeout triggers; request is served by Render (`X-Served-By: render-fallback`). |
| **Mini PC loses Wi-Fi or powers off mid-session** | Render is already warm from the Worker's 5-min background `ctx.waitUntil` health ping; next click fails over to Render with 0s cold start. |
| **Mini PC reboots (new Quick Tunnel URL)** | `registrar` detects the new `*.trycloudflare.com` URL within 15s and updates `MINIPC_TUNNEL_URL` in Workers KV. |
| **Release happens while Mini PC is OFF** | Render runs `alembic upgrade head` and updates immediately. When Mini PC later boots with old image, Worker sees `X-App-Version != EXPECTED_VERSION`, routes user requests to Render, and `registrar` triggers `watchtower` to pull the new image. Once restarted (~30s), Worker switches back to Mini PC. |
| **Child uses Mini PC for homework** | WSL2 is hard-capped at 1 GB RAM (out of 16 GB) and 2 cores; containers run headless in background with zero tray popups or open windows. |

---

## 5. Testing Strategy

1. **Backend Unit/Integration Tests (`backend/tests/`):**
   - Verify `GET /api/v1/health` returns `{"status": "ok", "version": "<version>"}`.
   - Verify `X-App-Version` header is present on responses.
2. **Cloudflare Worker Unit Tests (`deploy/cloudflare-worker/`):**
   - Test primary routing when Mini PC responds `200` with matching `X-App-Version` (`X-Served-By: minipc`).
   - Test fallback to Render when Mini PC times out or returns `502`/`530` (`X-Served-By: render-fallback`).
   - Test fallback to Render + background update trigger when Mini PC returns stale `X-App-Version`.
   - Test `PUT /__minipc/register` and `POST /__minipc/release` auth and validation.
3. **Registrar Unit Tests (`deploy/minipc/test_registrar.py`):**
   - Test parsing `cloudflared` Prometheus metrics for `https://*.trycloudflare.com` URL.
   - Test triggering Watchtower when Worker's `expected_version` differs from local `/api/v1/health` version.
