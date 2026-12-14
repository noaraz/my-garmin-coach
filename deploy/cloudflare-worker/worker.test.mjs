import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import worker, {
  isValidTunnelUrl,
  normalizeVersion,
  primaryTimeoutMs,
} from "./worker.mjs";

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
    RENDER_ORIGIN: "https://my-garmin-coach.onrender.com",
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
    calls.some((c) => c.url === "https://my-garmin-coach.onrender.com/api/v1/health"),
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
      throw new TypeError("Mini PC connection refused");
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

function timeoutError() {
  const err = new Error("The operation was aborted due to timeout");
  err.name = "TimeoutError";
  return err;
}

test("primaryTimeoutMs keeps fast failover for GET/HEAD and gives writes the long timeout", () => {
  const env = { PRIMARY_TIMEOUT_MS: "2500" };
  assert.equal(primaryTimeoutMs("GET", "/api/v1/profile", env), 2500);
  assert.equal(primaryTimeoutMs("HEAD", "/", env), 2500);
  assert.equal(primaryTimeoutMs("GET", "/api/v1/sync/all", env), 30000);
  for (const method of ["POST", "PUT", "PATCH", "DELETE"]) {
    assert.equal(primaryTimeoutMs(method, "/api/v1/auth/refresh", env), 30000);
  }
});

test("Does not replay a POST on Render when the Mini PC times out (it may have applied it)", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = { GARMINCOACH_KV: kv, RENDER_ORIGIN: "https://garmincoach.onrender.com" };
  let renderCalled = false;

  const mockFetch = async (url) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      throw timeoutError();
    }
    renderCalled = true;
    return new Response("{}", { status: 200 });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/auth/refresh", {
      method: "POST",
    }),
    env,
    createCtx(),
    mockFetch
  );

  assert.equal(resp.status, 504);
  assert.equal(resp.headers.get("X-Served-By"), "minipc-timeout");
  assert.equal(renderCalled, false);
});

test("Still falls back to Render for a GET when the Mini PC times out", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = { GARMINCOACH_KV: kv, RENDER_ORIGIN: "https://garmincoach.onrender.com" };

  const mockFetch = async (url) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      throw timeoutError();
    }
    return new Response("render ok", { status: 200 });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/profile"),
    env,
    createCtx(),
    mockFetch
  );

  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
});

test("Sends writes straight to Render when the heartbeat says the Mini PC runs a stale version", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    EXPECTED_VERSION: "1.10.0",
    MINIPC_HEARTBEAT: JSON.stringify({ last_seen_at: new Date().toISOString(), local_version: "1.9.1" }),
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = { GARMINCOACH_KV: kv, RENDER_ORIGIN: "https://garmincoach.onrender.com" };
  let minipcCalled = false;

  const mockFetch = async (url) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      minipcCalled = true;
      return new Response("{}", { status: 200, headers: { "X-App-Version": "1.9.1" } });
    }
    return new Response("{}", { status: 200, headers: { "X-App-Version": "1.10.0" } });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/auth/refresh", { method: "POST" }),
    env,
    createCtx(),
    mockFetch
  );

  assert.equal(minipcCalled, false);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
});

test("Returns the Mini PC response for a write it already applied, even on version mismatch", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    EXPECTED_VERSION: "1.10.0",
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = { GARMINCOACH_KV: kv, RENDER_ORIGIN: "https://garmincoach.onrender.com" };
  let renderCalled = false;

  const mockFetch = async (url) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      return new Response('{"access_token":"x"}', {
        status: 200,
        headers: { "X-App-Version": "1.9.1" },
      });
    }
    renderCalled = true;
    return new Response("{}", { status: 200 });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/auth/refresh", { method: "POST" }),
    env,
    createCtx(),
    mockFetch
  );

  assert.equal(renderCalled, false);
  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("X-Served-By"), "minipc-stale");
});

async function postRefresh(kvInit, minipcHandler) {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    LAST_RENDER_PING_MS: String(Date.now()),
    ...kvInit,
  });
  const env = { GARMINCOACH_KV: kv, RENDER_ORIGIN: "https://garmincoach.onrender.com" };
  const seen = { minipc: 0, render: 0 };
  const mockFetch = async (url) => {
    if (String(url).startsWith("https://happy-fox.trycloudflare.com")) {
      seen.minipc++;
      return minipcHandler();
    }
    seen.render++;
    return new Response("{}", { status: 200 });
  };
  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/auth/refresh", { method: "POST" }),
    env,
    createCtx(),
    mockFetch
  );
  return { resp, seen };
}

const okMinipc = () => new Response("{}", { status: 200, headers: { "X-App-Version": "1.10.0" } });

test("Fails a write over to Render when the Mini PC returns 5xx (app did not apply it)", async () => {
  const { resp, seen } = await postRefresh({ EXPECTED_VERSION: "1.10.0" }, () =>
    new Response("boom", { status: 500, headers: { "X-App-Version": "1.10.0" } })
  );
  assert.equal(seen.render, 1);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
});

test("Treats AbortError like a timeout for writes (no replay)", async () => {
  const { resp, seen } = await postRefresh({}, () => {
    const err = new Error("aborted");
    err.name = "AbortError";
    throw err;
  });
  assert.equal(resp.status, 504);
  assert.equal(seen.render, 0);
});

test("Sends writes to the Mini PC when the heartbeat is missing or malformed", async () => {
  for (const heartbeat of [undefined, "not json", JSON.stringify({ local_version: null })]) {
    const kvInit = { EXPECTED_VERSION: "1.10.0" };
    if (heartbeat !== undefined) kvInit.MINIPC_HEARTBEAT = heartbeat;
    const { resp, seen } = await postRefresh(kvInit, okMinipc);
    assert.equal(seen.minipc, 1, `heartbeat=${heartbeat}`);
    assert.equal(resp.headers.get("X-Served-By"), "minipc");
  }
});

test("Sends writes straight to Render when the heartbeat reports the app unhealthy", async () => {
  const { resp, seen } = await postRefresh(
    {
      EXPECTED_VERSION: "1.10.0",
      MINIPC_HEARTBEAT: JSON.stringify({
        last_seen_at: new Date().toISOString(),
        local_version: "1.10.0",
        app_healthy: false,
      }),
    },
    okMinipc
  );
  assert.equal(seen.minipc, 0);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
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

test("POST /__minipc/heartbeat requires bearer secret, stores sanitized heartbeat, and surfaces it on GET /__minipc/status", async () => {
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    EXPECTED_VERSION: "1.9.1",
  });
  const env = { GARMINCOACH_KV: kv, MINIPC_SYNC_SECRET: "topsecret" };
  const ctx = createCtx();

  const initialStatus = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/status"),
    env,
    ctx
  );
  assert.equal(initialStatus.status, 200);
  const initialJson = await initialStatus.json();
  assert.equal(initialJson.minipc_configured, true);
  assert.equal(initialJson.expected_version, "1.9.1");
  assert.equal(initialJson.heartbeat, null);

  const unauth = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/heartbeat", {
      method: "POST",
      body: JSON.stringify({ app_healthy: true }),
    }),
    env,
    ctx
  );
  assert.equal(unauth.status, 401);

  const nowIso = new Date().toISOString();
  const ok = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/heartbeat", {
      method: "POST",
      headers: {
        Authorization: "Bearer topsecret",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        last_seen_at: nowIso,
        local_version: "1.9.1",
        app_healthy: true,
        tunnel_assigned: true,
        tunnel_healthy: true,
        consecutive_tunnel_failures: 0,
        restart_count: 1,
        last_restart_at: nowIso,
        last_error: "https://happy-fox.trycloudflare.com failed",
      }),
    }),
    env,
    ctx
  );
  assert.equal(ok.status, 200);

  const statusResp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/status"),
    env,
    ctx
  );
  assert.equal(statusResp.status, 200);
  const statusJson = await statusResp.json();
  assert.equal(statusJson.heartbeat.online, true);
  assert.equal(statusJson.heartbeat.local_version, "1.9.1");
  assert.equal(statusJson.heartbeat.app_healthy, true);
  assert.equal(statusJson.heartbeat.tunnel_assigned, true);
  assert.equal(statusJson.heartbeat.tunnel_healthy, true);
  assert.equal(statusJson.heartbeat.consecutive_tunnel_failures, 0);
  assert.equal(statusJson.heartbeat.restart_count, 1);
  assert.equal(statusJson.heartbeat.last_restart_at, nowIso);
  assert.equal(statusJson.heartbeat.last_error.includes("trycloudflare.com"), false);
});

test("GET /__minipc/status marks heartbeat offline when last_seen_at is older than 25 minutes", async () => {
  const staleIso = new Date(Date.now() - 26 * 60 * 1000).toISOString();
  const kv = createMockKV({
    MINIPC_TUNNEL_URL: "https://happy-fox.trycloudflare.com",
    EXPECTED_VERSION: "1.9.1",
    MINIPC_HEARTBEAT: JSON.stringify({
      last_seen_at: staleIso,
      local_version: "1.9.1",
      app_healthy: true,
      tunnel_assigned: true,
      tunnel_healthy: true,
      consecutive_tunnel_failures: 0,
      restart_count: 0,
      last_restart_at: null,
      last_error: null,
    }),
  });
  const env = { GARMINCOACH_KV: kv, MINIPC_SYNC_SECRET: "topsecret" };
  const ctx = createCtx();

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/__minipc/status"),
    env,
    ctx
  );
  assert.equal(resp.status, 200);
  const body = await resp.json();
  assert.equal(body.heartbeat.online, false);
  assert.equal(body.heartbeat.last_seen_at, staleIso);
});

test("Default RENDER_ORIGIN in worker.mjs and wrangler.toml points to my-garmin-coach.onrender.com", async () => {
  const kv = createMockKV({
    LAST_RENDER_PING_MS: String(Date.now()),
  });
  const env = { GARMINCOACH_KV: kv, MINIPC_SYNC_SECRET: "sec" };
  const ctx = createCtx();
  let fetchedUrl = null;

  const mockFetch = async (url) => {
    fetchedUrl = String(url);
    return new Response("render ok", { status: 200 });
  };

  const resp = await worker.fetch(
    new Request("https://garmincoach.test.workers.dev/api/v1/health"),
    env,
    ctx,
    mockFetch
  );

  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("X-Served-By"), "render-fallback");
  assert.equal(fetchedUrl, "https://my-garmin-coach.onrender.com/api/v1/health");

  const wranglerToml = fs.readFileSync(new URL("./wrangler.toml", import.meta.url), "utf8");
  assert.match(wranglerToml, /RENDER_ORIGIN\s*=\s*"https:\/\/my-garmin-coach\.onrender\.com"/);
});
