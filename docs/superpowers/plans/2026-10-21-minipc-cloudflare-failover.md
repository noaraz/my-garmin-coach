# Mini PC Primary Hosting + Cloudflare Worker Failover Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable 0-second cold-start production hosting on a Windows 11 Mini PC (GMKtec NucBox G10) with automatic Cloudflare Worker failover to Render Free Tier, hot-standby Render warming during active sessions, Render-owned DB migrations, and dual deployment via `/release`.

**Architecture:** `Dockerfile.prod` bakes `frontend/package.json`'s version into `/app/static/VERSION`, which FastAPI exposes via `X-App-Version` and `GET /api/v1/health`. A Cloudflare Worker (`deploy/cloudflare-worker/worker.mjs`) routes user traffic to the Mini PC's Quick Tunnel URL stored in Workers KV (with a 2.5s timeout and `X-App-Version` match check against `EXPECTED_VERSION`), pings Render in `ctx.waitUntil` every 5 minutes during active use for hot standby, and falls back to Render when the Mini PC is offline or updating. On the Mini PC, a 4-container Docker Compose stack runs `uvicorn` (never running `alembic upgrade head`, which remains exclusively owned by Render), `cloudflared`, a stdlib Python `registrar` sidecar, and `watchtower`.

**Tech Stack:** FastAPI (Python 3.11), Cloudflare Workers (ES Modules JS + Workers KV + Node `node:test`), Docker Compose, `cloudflared` Quick Tunnel, `containrrr/watchtower`, GitHub Actions (`ghcr.io`), PowerShell (Windows 11 OpenSSH + `.wslconfig`).

**Spec:** `docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md`

## Global Constraints

- Cost must remain strictly `$0/month` with no custom domain required (`*.workers.dev` + `*.trycloudflare.com`).
- **Database migrations:** Only Render executes `alembic upgrade head` in production (`Dockerfile.prod` default `CMD`). The Mini PC `app` container overrides `command` to run `uvicorn src.api.app:app --host 0.0.0.0 --port 8000` directly and must never run `alembic upgrade head`.
- Version comparison across backend, Cloudflare Worker, and Mini PC `registrar` must normalize versions by stripping any leading `"v"` and surrounding whitespace (e.g. `"v1.8.5"` and `"1.8.5"` both normalize to `"1.8.5"`).
- `deploy/minipc/registrar.py` must use Python 3.11 standard library only (`urllib.request`, `json`, `re`, `time`, `os`) so it runs inside `python:3.11-slim` with zero `pip install` step.
- `deploy/cloudflare-worker/` tests must use Node's built-in test runner (`node --test`) so CI/local testing requires zero external npm packages.
- WSL2 on the GMKtec NucBox G10 must be capped at `memory=1GB` and `processors=2` in `%USERPROFILE%\.wslconfig`.

## Review Focus

1. **Leading-`v` version mismatch (`v1.8.5` vs `1.8.5`):** GitHub tags use `v1.8.5` while `frontend/package.json` uses `1.8.5`. If the Worker or `registrar` compares un-normalized strings, every request would false-mismatch and fall back to Render permanently. Tests must verify `"v1.8.5"` and `"1.8.5"` match.
2. **Empty or missing `/app/static/VERSION` file in local dev/tests:** When running outside Docker or when the file is empty/whitespace, `resolve_app_version()` must cleanly fall back to `APP_VERSION` env var or `"dev"` without raising `FileNotFoundError`.
3. **Malicious or malformed `tunnel_url` in `PUT /__minipc/register`:** Passing `http://...`, `https://evil.com`, or `https://abc.trycloudflare.com/path` must be rejected with `400 Bad Request` so the Worker cannot be turned into an open proxy.
4. **Non-GET request failover (`POST` / `PUT` with JSON body) & `Host` header rewriting:** If the Mini PC times out on a `POST /api/v1/workouts` request, the Worker must buffer the request body before the primary `fetch()` so the fallback `fetch()` to Render still sends the complete body. Additionally, forwarding the incoming `Host: garmincoach.<handle>.workers.dev` header to `*.trycloudflare.com` or `garmincoach.onrender.com` causes Cloudflare/Render to reject the request with 403/404 — the Worker must strip `Host` and set `X-Forwarded-Host` instead.
5. **Cloudflared metrics with multiple URLs or before tunnel is ready:** `extract_tunnel_url()` must ignore `https://api.trycloudflare.com` (Cloudflare's control plane URL that appears in `cloudflared` logs/metrics) and only match the assigned tunnel hostname (`https://<subdomain>.trycloudflare.com` where subdomain is not `api`).

---

## File Structure

- **Backend Version Reporting (Task 1):**
  - Modify: `Dockerfile.prod` — write `package.json` version to `/frontend/dist/VERSION` in Stage 1.
  - Modify: `backend/src/core/config.py` — add `resolve_app_version()` and `Settings.app_version`.
  - Modify: `backend/src/api/app.py` — add `X-App-Version` header in `SecurityHeadersMiddleware` and `"version"` field in `GET /api/v1/health`.
  - Create: `backend/tests/unit/test_app_version.py` — unit + ASGI tests (`class TestAppVersion`) for version resolution, `/api/v1/health`, and `X-App-Version`.
- **Cloudflare Worker Router (Task 2):**
  - Create: `deploy/cloudflare-worker/worker.mjs` — ES module Cloudflare Worker implementing control endpoints, primary->fallback routing, `Host` stripping + `X-Forwarded-Host`, body buffering, version guard, and 5-minute throttled Render hot-standby ping.
  - Create: `deploy/cloudflare-worker/wrangler.toml` — Cloudflare Worker config and KV binding template.
  - Create: `deploy/cloudflare-worker/worker.test.mjs` — `node:test` suite covering routing, failover, POST body replay, `Host` rewriting, version guard, hot-standby throttling, and auth.
- **Mini PC Stack, Registrar & Windows Scripts (Task 3):**
  - Create: `deploy/minipc/registrar.py` — stdlib sidecar script that extracts Quick Tunnel URL from `cloudflared` metrics, registers it with the Worker, and triggers Watchtower when `expected_version` changes.
  - Create: `backend/tests/unit/test_minipc_registrar.py` — pytest unit tests (`class TestMinipcRegistrar`) for `registrar.py`.
  - Create: `deploy/minipc/docker-compose.minipc.yml` — 4-service Docker Compose stack (`app`, `cloudflared`, `registrar`, `watchtower`).
  - Create: `deploy/minipc/setup-windows.ps1` — PowerShell provisioning script (`.wslconfig` 1GB cap, `C:\garmincoach` directory, scheduled task for headless startup).
  - Create: `deploy/minipc/README.md` — step-by-step guide (OpenSSH Server setup on Windows + Cloudflare Worker deployment + SSH commands from Mac).
- **Release Pipeline & Docs (Task 4):**
  - Modify: `.github/workflows/release.yml` — build & push `ghcr.io/noaraz/my-garmin-coach` image, trigger Render deploy, notify Cloudflare Worker `POST /__minipc/release`.
  - Modify: `.claude/commands/release.md` — add `CLOUDFLARE_WORKER_URL` / `MINIPC_SYNC_SECRET` pre-flight check and Worker/Mini PC post-deploy verification.
  - Modify: `RELEASING.md`, `STATUS.md`, `PLAN.md`, `CLAUDE.md`, `features/infrastructure/PLAN.md`, `features/infrastructure/CLAUDE.md`, `docs/decisions/2026-06-21-hosting-cold-start-comparison.md` — document dual deploy flow and update all required wrap-up docs.

---

### Task 1: Backend Version Header & Health Endpoint

**Files:**
- Modify: `Dockerfile.prod:1-28`
- Modify: `backend/src/core/config.py:16-88`
- Modify: `backend/src/api/app.py:28-88`
- Test: `backend/tests/unit/test_app_version.py`

**Interfaces:**
- Produces:
  - `resolve_app_version(static_version_file: Path | None = None, env_version: str | None = None) -> str` in `backend/src/core/config.py`
  - `Settings.app_version: str` in `backend/src/core/config.py`
  - `GET /api/v1/health` returning `{"status": "ok", "version": "<normalized_version>"}` and HTTP header `X-App-Version: <normalized_version>` on all responses from `create_app()`.

- [ ] **Step 1: Write the failing unit and endpoint tests in `backend/tests/unit/test_app_version.py`**

```python
from __future__ import annotations

from pathlib import Path
from httpx import ASGITransport, AsyncClient

from src.api.app import create_app
from src.core.config import get_settings, resolve_app_version


class TestAppVersion:
    def test_resolve_app_version_when_static_file_exists_prefers_file_and_strips_v(
        self, tmp_path: Path
    ) -> None:
        version_file = tmp_path / "VERSION"
        version_file.write_text("v1.8.5\n", encoding="utf-8")
        assert (
            resolve_app_version(static_version_file=version_file, env_version="v9.9.9")
            == "1.8.5"
        )

    def test_resolve_app_version_when_file_missing_falls_back_to_env(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / "MISSING"
        assert (
            resolve_app_version(static_version_file=missing, env_version="v1.9.0")
            == "1.9.0"
        )

    def test_resolve_app_version_when_file_empty_and_no_env_returns_dev(
        self, tmp_path: Path
    ) -> None:
        empty_file = tmp_path / "VERSION"
        empty_file.write_text("   \n", encoding="utf-8")
        assert resolve_app_version(static_version_file=empty_file, env_version="") == "dev"

    async def test_health_endpoint_and_response_header_include_normalized_version(
        self, monkeypatch: object
    ) -> None:
        get_settings.cache_clear()
        monkeypatch.setenv("APP_VERSION", "v1.8.5")  # type: ignore[attr-defined]
        try:
            app = create_app()
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/api/v1/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok", "version": "1.8.5"}
            assert resp.headers.get("X-App-Version") == "1.8.5"
        finally:
            get_settings.cache_clear()
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `backend/.venv/bin/pytest backend/tests/unit/test_app_version.py -v`
Expected: FAIL with `ImportError: cannot import name 'resolve_app_version' from 'src.core.config'`

- [ ] **Step 3: Implement `resolve_app_version`, `Settings.app_version`, `X-App-Version` header, and `Dockerfile.prod` version file**

1. In `backend/src/core/config.py`:
   - Add `_DEFAULT_STATIC_VERSION_FILE = Path(__file__).resolve().parent.parent.parent / "static" / "VERSION"`.
   - Implement `resolve_app_version(static_version_file: Path | None = None, env_version: str | None = None) -> str`:
     - Check `static_version_file or _DEFAULT_STATIC_VERSION_FILE`: if `.is_file()`, read text, `.strip().lstrip("v").strip()`. If non-empty, return it.
     - Check `env_version if env_version is not None else os.environ.get("APP_VERSION", "")`: `.strip().lstrip("v").strip()`. If non-empty, return it.
     - Return `"dev"`.
   - In `Settings`, add `app_version: str = ""` and in a validator/post-init (or `@model_validator(mode="after")`) set `self.app_version = resolve_app_version(env_version=self.app_version)` so `settings.app_version` is always normalized.
2. In `backend/src/api/app.py`:
   - Pass `app_version: str` into `SecurityHeadersMiddleware` (or read `get_settings().app_version`) and set `response.headers["X-App-Version"] = settings.app_version`.
   - Update `@application.get("/api/v1/health")` to return `{"status": "ok", "version": settings.app_version}`.
3. In `Dockerfile.prod`:
   - After `RUN npm run build` (line 11), add:
     `RUN node -p "require('./package.json').version" > /frontend/dist/VERSION`

- [ ] **Step 4: Run tests to verify they pass**

Run: `backend/.venv/bin/pytest backend/tests/unit/test_app_version.py -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit Task 1**

```bash
git add Dockerfile.prod backend/src/core/config.py backend/src/api/app.py backend/tests/unit/test_app_version.py
git commit -m "feat(api): expose normalized app version in /api/v1/health and X-App-Version header"
```

---

### Task 2: Cloudflare Worker Failover Router

**Files:**
- Create: `deploy/cloudflare-worker/worker.mjs`
- Create: `deploy/cloudflare-worker/wrangler.toml`
- Test: `deploy/cloudflare-worker/worker.test.mjs`

**Interfaces:**
- Consumes:
  - Backend `X-App-Version` response header and `/api/v1/health` endpoint from Task 1.
  - Cloudflare Worker bindings in `env`:
    - `env.GARMINCOACH_KV` (methods `.get(key)`, `.put(key, value)`)
    - `env.MINIPC_SYNC_SECRET` (string secret)
    - `env.RENDER_ORIGIN` (string, defaults to `"https://garmincoach.onrender.com"`)
    - `env.PRIMARY_TIMEOUT_MS` (optional number/string, defaults to `2500`)
- Produces:
  - Default export `{ fetch(request, env, ctx) }` in `deploy/cloudflare-worker/worker.mjs`
  - Named exports `normalizeVersion(v)` and `isValidTunnelUrl(url)` in `deploy/cloudflare-worker/worker.mjs`
  - Control routes:
    - `PUT /__minipc/register` (`Authorization: Bearer <MINIPC_SYNC_SECRET>`, body `{"tunnel_url": "https://<sub!=api>.trycloudflare.com"}`) -> `200 {"ok": true, "tunnel_url": ...}`
    - `POST /__minipc/release` (`Authorization: Bearer <MINIPC_SYNC_SECRET>`, body `{"version": "v1.8.6"}`) -> `200 {"ok": true, "expected_version": "1.8.6"}`
    - `GET /__minipc/status` -> `200 {"minipc_configured": boolean, "expected_version": string | null}`

- [ ] **Step 1: Write the failing `node:test` suite in `deploy/cloudflare-worker/worker.test.mjs`**

```javascript
import assert from "node:assert/strict";
import test from "node:test";
import worker, { isValidTunnelUrl, normalizeVersion } from "./worker.mjs";

function createMockKV(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    store,
    async get(key) {
      return store.has(key) ? store.get(key) : null;
    },
    async put(key, val) {
      store.set(key, String(val));
    },
  };
}

function createCtx() {
  const promises = [];
  return {
    promises,
    waitUntil(p) {
      promises.push(Promise.resolve(p));
    },
  };
}

test("normalizeVersion strips leading v and whitespace", () => {
  assert.equal(normalizeVersion(" v1.8.5 \n"), "1.8.5");
  assert.equal(normalizeVersion("1.8.5"), "1.8.5");
  assert.equal(normalizeVersion(""), "");
});

test("isValidTunnelUrl accepts valid Quick Tunnel URLs and rejects api.trycloudflare.com or paths", () => {
  assert.equal(isValidTunnelUrl("https://sunny-blue-river.trycloudflare.com"), true);
  assert.equal(isValidTunnelUrl("https://api.trycloudflare.com"), false);
  assert.equal(isValidTunnelUrl("http://sunny-blue-river.trycloudflare.com"), false);
  assert.equal(isValidTunnelUrl("https://sunny-blue-river.trycloudflare.com/extra"), false);
  assert.equal(isValidTunnelUrl("https://evil.example.com"), false);
});

test("PUT /__minipc/register requires bearer secret and validates tunnel_url", async () => {
  const kv = createMockKV();
  const env = { GARMINCOACH_KV: kv, MINIPC_SYNC_SECRET: "topsecret" };
  const ctx = createCtx();

  const unauth = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/register", {
      method: "PUT",
      body: JSON.stringify({ tunnel_url: "https://happy-fox.trycloudflare.com" }),
    }),
    env,
    ctx
  );
  assert.equal(unauth.status, 401);

  const badUrl = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/register", {
      method: "PUT",
      headers: { Authorization: "Bearer topsecret" },
      body: JSON.stringify({ tunnel_url: "https://evil.com" }),
    }),
    env,
    ctx
  );
  assert.equal(badUrl.status, 400);

  const ok = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/register", {
      method: "PUT",
      headers: { Authorization: "Bearer topsecret" },
      body: JSON.stringify({ tunnel_url: "https://happy-fox.trycloudflare.com" }),
    }),
    env,
    ctx
  );
  assert.equal(ok.status, 200);
  assert.equal(kv.store.get("MINIPC_TUNNEL_URL"), "https://happy-fox.trycloudflare.com");
});

test("Routes to Mini PC when online and version matches, and triggers background Render ping", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    EXPECTED_VERSION: "1.8.5",
  });
  const env = {
    GARMINCOACH_KV: kv,
    MINIPC_SYNC_SECRET: "sec",
    RENDER_ORIGIN: "https://garmincoach.onrender.com",
  };
  const ctx = createCtx();
  const calls = [];

  const mockFetch = async (url, init) => {
    calls.push({ url: String(url), method: init?.method || "GET" });
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "X-App-Version": "v1.8.5" },
      });
    }
    return new Response("render ok", { status: 200 });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/profile"),
    env,
    ctx,
    mockFetch
  );
  await Promise.all(ctx.promises);

  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("X-Served-By"), "minipc");
  assert.equal(
    calls.some((c) => c.url === "https://garmincoach.onrender.com/api/v1/health"),
    true
  );
});

test("Falls back to Render when Mini PC returns stale X-App-Version", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    EXPECTED_VERSION: "1.9.0",
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = {
    GARMINCOACH_KV: kv,
    MINIPC_SYNC_SECRET: "sec",
    RENDER_ORIGIN: "https://garmincoach.onrender.com",
  };
  const ctx = createCtx();

  const mockFetch = async (url) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      return new Response("old ui", {
        status: 200,
        headers: { "X-App-Version": "1.8.5" },
      });
    }
    return new Response("new render ui", {
      status: 200,
      headers: { "X-App-Version": "1.9.0" },
    });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/calendar"),
    env,
    ctx,
    mockFetch
  );
  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
  assert.equal(await resp.text(), "new render ui");
});

test("Preserves POST request body when failing over from Mini PC to Render", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = {
    GARMINCOACH_KV: kv,
    MINIPC_SYNC_SECRET: "sec",
    RENDER_ORIGIN: "https://garmincoach.onrender.com",
  };
  const ctx = createCtx();
  let renderReceivedBody = null;

  const mockFetch = async (url, init) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      throw new Error("Mini PC connection timed out");
    }
    renderReceivedBody = init?.body ? new TextDecoder().decode(init.body) : null;
    return new Response(JSON.stringify({ created: true }), { status: 201 });
  };

  const payload = JSON.stringify({ name: "Tempo Run" });
  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/workouts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: payload,
    }),
    env,
    ctx,
    mockFetch
  );

  assert.equal(resp.status, 201);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
  assert.equal(renderReceivedBody, payload);
});

test("Strips incoming Host header and sets X-Forwarded-Host on forwarded requests", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = {
    GARMINCOACH_KV: kv,
    MINIPC_SYNC_SECRET: "sec",
    RENDER_ORIGIN: "https://garmincoach.onrender.com",
  };
  const ctx = createCtx();
  let forwardedHeaders = null;

  const mockFetch = async (_url, init) => {
    forwardedHeaders = new Headers(init?.headers);
    return new Response("ok", { status: 200, headers: { "X-App-Version": "1.8.5" } });
  };

  await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/health", {
      headers: { Host: "garmincoach.test.workers.dev", Cookie: "refresh_token=abc" },
    }),
    env,
    ctx,
    mockFetch
  );

  assert.equal(forwardedHeaders.get("Host"), null);
  assert.equal(forwardedHeaders.get("X-Forwarded-Host"), "garmincoach.test.workers.dev");
  assert.equal(forwardedHeaders.get("Cookie"), "refresh_token=abc");
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `node --test deploy/cloudflare-worker/worker.test.mjs`
Expected: FAIL with `ERR_MODULE_NOT_FOUND` for `./worker.mjs`

- [ ] **Step 3: Implement `deploy/cloudflare-worker/worker.mjs` and `deploy/cloudflare-worker/wrangler.toml`**

1. In `deploy/cloudflare-worker/worker.mjs`:
   - Export `normalizeVersion(v)`: `String(v || "").trim().replace(/^v/i, "").trim()`.
   - Export `isValidTunnelUrl(url)`: matches `/^https:\/\/(?!api\.)[a-z0-9-]+\.trycloudflare\.com$/i`.
   - Implement `fetch(request, env, ctx, fetchImpl = globalThis.fetch)`:
     - Handle control endpoints `/__minipc/register` (`PUT`), `/__minipc/release` (`POST`), and `/__minipc/status` (`GET`).
     - Buffer non-GET/HEAD request body once via `await request.arrayBuffer()` so both primary and fallback fetches receive the complete body.
     - Trigger background Render hot-standby ping (`ctx.waitUntil(maybePingRender(env, fetchImpl))`) if `Date.now() - Number(await env.GARMINCOACH_KV.get("LAST_RENDER_PING_MS") || 0) >= 300_000`.
     - Forward to `MINIPC_TUNNEL_URL` with `AbortSignal.timeout(timeoutMs)` (`30000` for `/api/v1/sync` or `/api/v1/calendar/activities/export`, else `Number(env.PRIMARY_TIMEOUT_MS || 2500)`).
     - Verify `resp.status < 500` and (when `EXPECTED_VERSION` is set in KV) `normalizeVersion(resp.headers.get("X-App-Version")) === normalizeVersion(expectedVersion)`.
     - Return response with `X-Served-By: minipc`, or on error/5xx/version-mismatch forward to `env.RENDER_ORIGIN || "https://garmincoach.onrender.com"` and return with `X-Served-By: render-fallback`.
2. In `deploy/cloudflare-worker/wrangler.toml`:
   - Configure `name = "garmincoach"`, `main = "worker.mjs"`, `compatibility_date = "2026-06-01"`, `[vars] RENDER_ORIGIN = "https://garmincoach.onrender.com"`, and `[[kv_namespaces]] binding = "GARMINCOACH_KV"`.

- [ ] **Step 4: Run the Worker tests to verify they pass**

Run: `node --test deploy/cloudflare-worker/worker.test.mjs`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit Task 2**

```bash
git add deploy/cloudflare-worker/worker.mjs deploy/cloudflare-worker/wrangler.toml deploy/cloudflare-worker/worker.test.mjs
git commit -m "feat(infra): add Cloudflare Worker failover router with version guard and hot-standby ping"
```

---

### Task 3: Mini PC Docker Stack, Registrar Sidecar & Windows Setup Scripts

**Files:**
- Create: `deploy/minipc/registrar.py`
- Create: `backend/tests/unit/test_minipc_registrar.py`
- Create: `deploy/minipc/docker-compose.minipc.yml`
- Create: `deploy/minipc/setup-windows.ps1`
- Create: `deploy/minipc/README.md`

**Interfaces:**
- Consumes:
  - Worker endpoints `PUT /__minipc/register` and `GET /__minipc/status` from Task 2.
  - Local app health endpoint `GET http://app:8000/api/v1/health` from Task 1.
- Produces:
  - `extract_tunnel_url(metrics_text: str) -> str | None` in `deploy/minipc/registrar.py`
  - `normalize_version(v: str | None) -> str` in `deploy/minipc/registrar.py`
  - `should_trigger_watchtower(local_version: str | None, expected_version: str | None) -> bool` in `deploy/minipc/registrar.py`
  - `sync_once(state: dict[str, str | None], config: RegistrarConfig, http_get: Callable, http_request: Callable) -> dict[str, str | None]` in `deploy/minipc/registrar.py`

- [ ] **Step 1: Write the failing pytest tests in `backend/tests/unit/test_minipc_registrar.py`**

```python
from __future__ import annotations

import importlib.util
from pathlib import Path

_REGISTRAR_PATH = Path(__file__).resolve().parents[3] / "deploy" / "minipc" / "registrar.py"
_spec = importlib.util.spec_from_file_location("minipc_registrar", _REGISTRAR_PATH)
assert _spec and _spec.loader
registrar = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(registrar)


class TestMinipcRegistrar:
    def test_extract_tunnel_url_when_metrics_contain_api_and_user_host_returns_user_host(
        self,
    ) -> None:
        sample_metrics = """
        # HELP cloudflared_tunnel_user_hostnames_counts
        cloudflared_control{url="https://api.trycloudflare.com"} 1
        cloudflared_tunnel_user_hostnames_counts{userHostname="https://bright-calm-meadow.trycloudflare.com"} 1
        """
        assert (
            registrar.extract_tunnel_url(sample_metrics)
            == "https://bright-calm-meadow.trycloudflare.com"
        )

    def test_should_trigger_watchtower_when_versions_compared_normalizes_leading_v(
        self,
    ) -> None:
        assert registrar.should_trigger_watchtower("v1.8.5", "1.8.5") is False
        assert registrar.should_trigger_watchtower("1.8.5", "v1.8.6") is True
        assert registrar.should_trigger_watchtower("1.8.5", None) is False
        assert registrar.should_trigger_watchtower("1.8.5", "dev") is False

    def test_sync_once_when_tunnel_changes_and_version_stale_registers_and_updates(
        self,
    ) -> None:
        calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

        def fake_get(url: str) -> str:
            if "cloudflared:2000/metrics" in url:
                return 'userHostname="https://swift-green-owl.trycloudflare.com"'
            if "/__minipc/status" in url:
                return '{"minipc_configured": true, "expected_version": "1.9.0"}'
            if "app:8000/api/v1/health" in url:
                return '{"status": "ok", "version": "1.8.5"}'
            raise AssertionError(f"Unexpected GET {url}")

        def fake_request(
            method: str, url: str, headers: dict[str, str], body: bytes | None
        ) -> int:
            calls.append((method, url, headers, body))
            return 200

        cfg = registrar.RegistrarConfig(
            worker_url="https://garmincoach.noa.workers.dev",
            sync_secret="sync-secret",
            watchtower_token="wt-secret",
        )
        state = registrar.sync_once(
            state={"last_tunnel_url": None},
            config=cfg,
            http_get=fake_get,
            http_request=fake_request,
        )

        assert state["last_tunnel_url"] == "https://swift-green-owl.trycloudflare.com"
        assert any(
            m == "PUT" and u.endswith("/__minipc/register") for m, u, _, _ in calls
        )
        assert any(
            m == "POST" and u == "http://watchtower:8080/v1/update"
            for m, u, _, _ in calls
        )
```

- [ ] **Step 2: Run pytest to verify it fails**

Run: `backend/.venv/bin/pytest backend/tests/unit/test_minipc_registrar.py -v`
Expected: FAIL with `FileNotFoundError` / `AssertionError` (`deploy/minipc/registrar.py` does not exist yet)

- [ ] **Step 3: Implement `deploy/minipc/registrar.py`, `docker-compose.minipc.yml`, `setup-windows.ps1`, and `README.md`**

1. In `deploy/minipc/registrar.py`:
   - Implement `RegistrarConfig` dataclass (`worker_url`, `sync_secret`, `watchtower_token`, `metrics_url="http://cloudflared:2000/metrics"`, `app_health_url="http://app:8000/api/v1/health"`, `watchtower_update_url="http://watchtower:8080/v1/update"`).
   - Implement `extract_tunnel_url(metrics_text: str) -> str | None` using `re.findall(r"https://([a-z0-9-]+)\.trycloudflare\.com", metrics_text, re.IGNORECASE)` and returning the first match whose subdomain != `"api"`.
   - Implement `normalize_version` and `should_trigger_watchtower`.
   - Implement `sync_once` and `main()` loop (15s interval).
2. In `deploy/minipc/docker-compose.minipc.yml`:
   - Define `app` (`ghcr.io/noaraz/my-garmin-coach:latest`, `env_file: .env.prod`, `command: ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]`, `expose: ["8000"]`, `restart: unless-stopped`).
   - Define `cloudflared` (`cloudflare/cloudflared:latest`, `command: ["tunnel", "--no-autoupdate", "--metrics", "0.0.0.0:2000", "--url", "http://app:8000"]`, `restart: unless-stopped`).
   - Define `registrar` (`python:3.11-slim`, mounts `./registrar.py:/app/registrar.py:ro`, `command: ["python", "-u", "/app/registrar.py"]`, `restart: unless-stopped`).
   - Define `watchtower` (`containrrr/watchtower:latest`, mounts `/var/run/docker.sock:/var/run/docker.sock`, `command: ["--http-api-update", "--http-api-periodic-polls", "--interval", "3600", "--cleanup", "app"]`, env `WATCHTOWER_HTTP_API_TOKEN=${WATCHTOWER_HTTP_API_TOKEN}`, `restart: unless-stopped`).
     - **Superseded (#124):** the positional `"app"` name filter never matched Compose's `garmincoach-app-1`; Watchtower now uses `--label-enable` and `app` carries `com.centurylinklabs.watchtower.enable=true`.
3. In `deploy/minipc/setup-windows.ps1` and `deploy/minipc/README.md`:
   - Document the 4-line Admin PowerShell snippet to enable Windows `sshd` and print the local IP + username for SSH from Mac.
   - Write `setup-windows.ps1` to configure `%USERPROFILE%\.wslconfig` (`memory=1GB`, `processors=2`, `swap=0`), create `C:\garmincoach`, and register a scheduled task to start the compose stack headlessly on boot.

- [ ] **Step 4: Run pytest to verify it passes**

Run: `backend/.venv/bin/pytest backend/tests/unit/test_minipc_registrar.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit Task 3**

```bash
git add deploy/minipc/registrar.py backend/tests/unit/test_minipc_registrar.py deploy/minipc/docker-compose.minipc.yml deploy/minipc/setup-windows.ps1 deploy/minipc/README.md
git commit -m "feat(infra): add Mini PC Docker stack, tunnel registrar, and Windows SSH setup scripts"
```

---

### Task 4: Release Workflow, `/release` Skill & Documentation Updates

**Files:**
- Modify: `.github/workflows/release.yml:103-109`
- Modify: `.claude/commands/release.md:144-156,228-271`
- Modify: `RELEASING.md:26-40`
- Modify: `docs/decisions/2026-06-21-hosting-cold-start-comparison.md:1-10`
- Modify: `PLAN.md`
- Modify: `STATUS.md`
- Modify: `CLAUDE.md`
- Modify: `features/infrastructure/PLAN.md`
- Modify: `features/infrastructure/CLAUDE.md`

**Interfaces:**
- Consumes:
  - `Dockerfile.prod` from Task 1
  - Cloudflare Worker `POST /__minipc/release` and `GET /__minipc/status` from Task 2
- Produces:
  - Updated `deploy` job in `.github/workflows/release.yml` that publishes `ghcr.io/noaraz/my-garmin-coach:<tag>` + `:latest`, triggers Render deploy (which runs `alembic upgrade head`), and notifies `POST ${CLOUDFLARE_WORKER_URL}/__minipc/release`.

- [ ] **Step 1: Update `.github/workflows/release.yml` `deploy` job**

In `.github/workflows/release.yml`:
- Rename `deploy` job display name to `Deploy to Render & Mini PC` and grant `permissions: contents: read, packages: write`.
- Add steps to checkout repo, log in to `ghcr.io` via `docker/login-action@v3` (`username: ${{ github.actor }}`, `password: ${{ secrets.GITHUB_TOKEN }}`), build and push `Dockerfile.prod` with `GOOGLE_CLIENT_ID=${{ secrets.GOOGLE_CLIENT_ID }}` tagged as `ghcr.io/noaraz/my-garmin-coach:${{ github.ref_name }}` and `ghcr.io/noaraz/my-garmin-coach:latest`.
- Keep `Trigger Render deploy` (`curl -f -X POST "${{ secrets.RENDER_DEPLOY_HOOK_URL }}"`).
- Add `Notify Cloudflare Worker of new release` step (runs when `secrets.CLOUDFLARE_WORKER_URL` and `secrets.MINIPC_SYNC_SECRET` are non-empty):
  ```bash
  VERSION="${GITHUB_REF_NAME#v}"
  curl -f -X POST "${CLOUDFLARE_WORKER_URL%/}/__minipc/release" \
    -H "Authorization: Bearer ${MINIPC_SYNC_SECRET}" \
    -H "Content-Type: application/json" \
    -d "{\"version\":\"${VERSION}\"}"
  ```

- [ ] **Step 2: Update `.claude/commands/release.md`, `RELEASING.md`, `docs/decisions/2026-06-21-hosting-cold-start-comparison.md`, `PLAN.md`, `STATUS.md`, `CLAUDE.md`, `features/infrastructure/PLAN.md`, and `features/infrastructure/CLAUDE.md`**

1. In `.claude/commands/release.md`:
   - Step 6: check `CLOUDFLARE_WORKER_URL` and `MINIPC_SYNC_SECRET` in `gh secret list`.
   - Step 10 & 11: document dual deploy verification (checking `/api/v1/health` version on both `garmincoach.onrender.com` and the Cloudflare Worker URL, plus `X-Served-By`).
2. In `RELEASING.md`: update workflow table and release diagram to reflect `ghcr.io` image push + Render migration/deploy + Cloudflare Worker version notification.
3. In `docs/decisions/2026-06-21-hosting-cold-start-comparison.md`: update status header to link to `docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md`.
4. In `PLAN.md`, `STATUS.md`, `CLAUDE.md`, `features/infrastructure/PLAN.md`, and `features/infrastructure/CLAUDE.md`: record the Mini PC + Cloudflare Worker Failover infrastructure addition and patterns (per `wrap-up-docs-check`).

- [ ] **Step 3: Run full test verification**

Run: `backend/.venv/bin/pytest backend/tests/unit/test_app_version.py backend/tests/unit/test_minipc_registrar.py -v && node --test deploy/cloudflare-worker/worker.test.mjs`
Expected: PASS (all unit and Worker tests pass)

- [ ] **Step 4: Commit Task 4**

```bash
git add .github/workflows/release.yml .claude/commands/release.md RELEASING.md docs/decisions/2026-06-21-hosting-cold-start-comparison.md PLAN.md STATUS.md CLAUDE.md features/infrastructure/PLAN.md features/infrastructure/CLAUDE.md
git commit -m "ci(release): publish ghcr.io image and notify Cloudflare Worker on release"
```

---

## 🛑 Hands-On Provisioning Checkpoint — When to Start a Fresh Session for Mini PC & SSH Setup

**Do NOT set up the physical Mini PC in this coding session.**

Once **Tasks 1–4 above are implemented and merged to `main`**, start a **fresh session** dedicated strictly to:
1. Deploying your Cloudflare Worker (`garmincoach.<handle>.workers.dev`).
2. Connecting from your Mac to your **GMKtec NucBox G10** over SSH.
3. Running the automated Windows background setup (`setup-windows.ps1` + `docker-compose.minipc.yml`).

### Before (or at the start of) that Fresh Session: 2-Minute Step on the Mini PC
On the Windows 11 Mini PC, open **PowerShell as Administrator** (Right-click Start → **Terminal (Admin)**) and run:

```powershell
# 1. Install and start Windows OpenSSH Server
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType 'Automatic'

# 2. Print your username and local IP address so we can SSH from your Mac
Write-Host "Username: $env:USERNAME"
Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback' } | Select-Object InterfaceAlias, IPAddress
```

### Prompt to Copy-Paste into Your Fresh Session
When you open the new session on your Mac, paste this:

> ```text
> I merged the Mini PC + Cloudflare failover code (`docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md` and `deploy/minipc/README.md`).
> Help me set up:
> 1. The Cloudflare Worker + KV namespace from `deploy/cloudflare-worker/`
> 2. SSH into my Windows Mini PC (`<USERNAME>@<IP_ADDRESS>`) from my Mac and configure the background Docker stack using `deploy/minipc/`.
> ```
