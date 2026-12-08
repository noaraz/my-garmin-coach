import assert from "node:assert/strict";
import fs from "node:fs";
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
