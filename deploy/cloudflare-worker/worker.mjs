const DEFAULT_RENDER_ORIGIN = "https://my-garmin-coach.onrender.com";
const DEFAULT_PRIMARY_TIMEOUT_MS = 2500;
const LONG_RUNNING_TIMEOUT_MS = 30000;
const RENDER_PING_INTERVAL_MS = 300000;
const HEARTBEAT_STALE_MS = 25 * 60 * 1000;

function redactTunnelHosts(value) {
  if (typeof value !== "string") return value ?? null;
  return value.replace(
    /https?:\/\/[a-z0-9-]+\.trycloudflare\.com/gi,
    "<tunnel-url>"
  );
}

function sanitizeHeartbeat(payload) {
  const lastSeenAt =
    typeof payload?.last_seen_at === "string" && payload.last_seen_at.trim()
      ? payload.last_seen_at.trim()
      : new Date().toISOString();
  return {
    last_seen_at: lastSeenAt,
    local_version:
      typeof payload?.local_version === "string" ? payload.local_version : null,
    app_healthy: Boolean(payload?.app_healthy),
    tunnel_assigned: Boolean(payload?.tunnel_assigned),
    tunnel_healthy: Boolean(payload?.tunnel_healthy),
    consecutive_tunnel_failures: Number(
      payload?.consecutive_tunnel_failures || 0
    ),
    restart_count: Number(payload?.restart_count || 0),
    last_restart_at:
      typeof payload?.last_restart_at === "string"
        ? payload.last_restart_at
        : null,
    last_error: redactTunnelHosts(payload?.last_error ?? null),
  };
}

function formatStatusHeartbeat(raw) {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    const clean = sanitizeHeartbeat(parsed);
    const seenMs = Date.parse(clean.last_seen_at);
    const online =
      Number.isFinite(seenMs) && Date.now() - seenMs <= HEARTBEAT_STALE_MS;
    return {
      online,
      ...clean,
    };
  } catch {
    return null;
  }
}

export function normalizeVersion(v) {
  return String(v || "")
    .trim()
    .replace(/^v/i, "")
    .trim();
}

const IDEMPOTENT_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

// Writes get the long timeout: once the Mini PC may have applied a write, it
// must never be replayed on Render (a replayed POST /auth/refresh reuses an
// already-rotated refresh token, which the backend treats as theft and
// revokes every session). Neon cold starts routinely exceed 2.5s.
export function primaryTimeoutMs(method, pathname, env) {
  const isLongRoute =
    pathname.startsWith("/api/v1/sync") ||
    pathname.startsWith("/api/v1/calendar/activities/export");
  if (isLongRoute || !IDEMPOTENT_METHODS.has(method)) {
    return LONG_RUNNING_TIMEOUT_MS;
  }
  return Number(env?.PRIMARY_TIMEOUT_MS || DEFAULT_PRIMARY_TIMEOUT_MS);
}

// True when the last heartbeat says a write would not be served correctly:
// stale version, or app reported unhealthy (a wedged app would otherwise cost
// the full 30s write timeout before a 504). Missing/malformed → false.
function heartbeatBlocksWrites(heartbeatRaw, normalizedExpected) {
  if (!heartbeatRaw) return false;
  try {
    const hb = JSON.parse(heartbeatRaw);
    if (hb?.app_healthy === false) return true;
    const local = normalizeVersion(hb?.local_version);
    return Boolean(normalizedExpected) && Boolean(local) && local !== normalizedExpected;
  } catch {
    return false;
  }
}

export function isValidTunnelUrl(url) {
  return /^https:\/\/(?!api\.)[a-z0-9-]+\.trycloudflare\.com$/i.test(
    String(url || "").trim()
  );
}

function isAuthorized(request, env) {
  const secret = String(env?.MINIPC_SYNC_SECRET || "");
  if (!secret) return false;
  const auth = request.headers.get("Authorization") || "";
  const expected = `Bearer ${secret}`;
  if (auth.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < auth.length; i++) {
    diff |= auth.charCodeAt(i) ^ expected.charCodeAt(i);
  }
  return diff === 0;
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function buildForwardedHeaders(request, originalHost) {
  const headers = new Headers(request.headers);
  headers.delete("Host");
  headers.delete("host");
  if (originalHost) {
    headers.set("X-Forwarded-Host", originalHost);
  }
  return headers;
}

function withServedBy(response, servedBy) {
  const headers = new Headers(response.headers);
  headers.set("X-Served-By", servedBy);
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

async function maybePingRender(env, fetchImpl) {
  try {
    const kv = env?.GARMINCOACH_KV;
    const now = Date.now();
    const lastPing = Number((await kv?.get("LAST_RENDER_PING_MS")) || 0);
    if (now - lastPing < RENDER_PING_INTERVAL_MS) {
      return;
    }
    await kv?.put("LAST_RENDER_PING_MS", String(now));
    const renderOrigin = (env?.RENDER_ORIGIN || DEFAULT_RENDER_ORIGIN).replace(
      /\/+$/,
      ""
    );
    await fetchImpl(`${renderOrigin}/api/v1/health`, { method: "GET" });
  } catch {
    // Ignore background hot-standby ping failures
  }
}

export default {
  async fetch(request, env, ctx, fetchImpl = globalThis.fetch) {
    const url = new URL(request.url);
    const kv = env?.GARMINCOACH_KV;

    // Control endpoints
    if (url.pathname === "/__minipc/register" && request.method === "PUT") {
      if (!isAuthorized(request, env)) {
        return jsonResponse({ detail: "Unauthorized" }, 401);
      }
      let payload;
      try {
        payload = await request.json();
      } catch {
        return jsonResponse({ detail: "Invalid JSON" }, 400);
      }
      const tunnelUrl = String(payload?.tunnel_url || "").trim();
      if (!isValidTunnelUrl(tunnelUrl)) {
        return jsonResponse({ detail: "Invalid tunnel_url" }, 400);
      }
      await kv.put("MINIPC_TUNNEL_URL", tunnelUrl);
      return jsonResponse({ ok: true, tunnel_url: tunnelUrl });
    }

    if (url.pathname === "/__minipc/release" && request.method === "POST") {
      if (!isAuthorized(request, env)) {
        return jsonResponse({ detail: "Unauthorized" }, 401);
      }
      let payload;
      try {
        payload = await request.json();
      } catch {
        return jsonResponse({ detail: "Invalid JSON" }, 400);
      }
      const expectedVersion = normalizeVersion(payload?.version);
      if (!expectedVersion) {
        return jsonResponse({ detail: "Missing version" }, 400);
      }
      await kv.put("EXPECTED_VERSION", expectedVersion);
      return jsonResponse({ ok: true, expected_version: expectedVersion });
    }

    if (url.pathname === "/__minipc/heartbeat" && request.method === "POST") {
      if (!isAuthorized(request, env)) {
        return jsonResponse({ detail: "Unauthorized" }, 401);
      }
      let payload;
      try {
        payload = await request.json();
      } catch {
        return jsonResponse({ detail: "Invalid JSON" }, 400);
      }
      const heartbeat = sanitizeHeartbeat(payload);
      await kv.put("MINIPC_HEARTBEAT", JSON.stringify(heartbeat));
      return jsonResponse({ ok: true });
    }

    if (url.pathname === "/__minipc/status" && request.method === "GET") {
      const [tunnelUrl, expectedVersion, heartbeatRaw] = await Promise.all([
        kv?.get("MINIPC_TUNNEL_URL"),
        kv?.get("EXPECTED_VERSION"),
        kv?.get("MINIPC_HEARTBEAT"),
      ]);
      return jsonResponse({
        minipc_configured: Boolean(tunnelUrl),
        expected_version: expectedVersion || null,
        heartbeat: formatStatusHeartbeat(heartbeatRaw),
      });
    }

    // Buffer non-GET/HEAD body once so failover can replay it cleanly
    const hasBody = request.method !== "GET" && request.method !== "HEAD";
    const bodyBuffer = hasBody ? await request.arrayBuffer() : undefined;
    const forwardedHeaders = buildForwardedHeaders(request, url.host);

    // Hot-standby background ping to Render
    if (ctx?.waitUntil) {
      ctx.waitUntil(maybePingRender(env, fetchImpl));
    }

    const [tunnelUrl, expectedVersion, heartbeatRaw] = await Promise.all([
      kv?.get("MINIPC_TUNNEL_URL"),
      kv?.get("EXPECTED_VERSION"),
      kv?.get("MINIPC_HEARTBEAT"),
    ]);
    const normalizedExpected = normalizeVersion(expectedVersion);
    const isWrite = !IDEMPOTENT_METHODS.has(request.method);

    // Writes must never be applied on the Mini PC and then replayed on Render.
    // Skip the Mini PC up front when its last heartbeat says it can't serve them.
    const skipMinipcForWrite =
      isWrite && heartbeatBlocksWrites(heartbeatRaw, normalizedExpected);

    if (tunnelUrl && isValidTunnelUrl(tunnelUrl) && !skipMinipcForWrite) {
      const timeoutMs = primaryTimeoutMs(request.method, url.pathname, env);

      try {
        const targetUrl = `${tunnelUrl.replace(/\/+$/, "")}${url.pathname}${url.search}`;
        const primaryResp = await fetchImpl(targetUrl, {
          method: request.method,
          headers: forwardedHeaders,
          body: bodyBuffer,
          redirect: "manual",
          signal: AbortSignal.timeout(timeoutMs),
        });

        if (primaryResp.status < 500) {
          const actualVersion = normalizeVersion(
            primaryResp.headers.get("X-App-Version")
          );
          if (!normalizedExpected || actualVersion === normalizedExpected) {
            return withServedBy(primaryResp, "minipc");
          }
          if (isWrite) {
            // Already applied on the Mini PC — replaying on Render would apply it twice.
            return withServedBy(primaryResp, "minipc-stale");
          }
        }
      } catch (err) {
        // A timed-out write may already be applied on the Mini PC: replaying
        // it on Render could double-apply it, so fail instead of falling back.
        const timedOut = err?.name === "TimeoutError" || err?.name === "AbortError";
        if (timedOut && isWrite) {
          return withServedBy(
            jsonResponse({ detail: "Upstream timed out" }, 504),
            "minipc-timeout"
          );
        }
        // Mini PC offline (request never delivered) or GET timed out — fall through to Render.
        // Writes that got a 5xx above also fall through: the app did not apply them
        // (tunnel-down 530/1033, or a 500 whose transaction rolled back). The
        // release rollout relies on this while the Mini PC may briefly run new
        // code against a not-yet-migrated schema.
      }
    }

    const renderOrigin = (env?.RENDER_ORIGIN || DEFAULT_RENDER_ORIGIN).replace(
      /\/+$/,
      ""
    );
    const fallbackUrl = `${renderOrigin}${url.pathname}${url.search}`;
    const fallbackResp = await fetchImpl(fallbackUrl, {
      method: request.method,
      headers: forwardedHeaders,
      body: bodyBuffer,
      redirect: "manual",
    });
    return withServedBy(fallbackResp, "render-fallback");
  },
};
