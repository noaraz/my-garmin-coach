from __future__ import annotations

import http.client
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_TUNNEL_REGEX = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com", re.IGNORECASE)
_HA_CONN_REGEX = re.compile(
    r"^cloudflared_tunnel_ha_connections\s+([0-9]+(?:\.[0-9]+)?)\s*$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class RegistrarConfig:
    worker_url: str
    sync_secret: str
    watchtower_token: str
    metrics_url: str = "http://cloudflared:2000/metrics"
    app_health_url: str = "http://app:8000/api/v1/health"
    watchtower_update_url: str = "http://watchtower:8080/v1/update"
    fast_interval_seconds: int = 15
    healthy_interval_seconds: int = 600
    failure_threshold: int = 3
    restart_cooldown_seconds: int = 90
    heartbeat_interval_seconds: int = 600


def extract_tunnel_url(metrics_text: str) -> str | None:
    """Return the active Quick Tunnel URL from cloudflared Prometheus metrics."""
    for match in _TUNNEL_REGEX.finditer(metrics_text or ""):
        subdomain = match.group(1).lower()
        if subdomain != "api":
            return f"https://{subdomain}.trycloudflare.com"
    return None


def extract_ha_connections(metrics_text: str) -> int | None:
    """Return cloudflared_tunnel_ha_connections gauge value, or None if absent."""
    match = _HA_CONN_REGEX.search(metrics_text or "")
    if not match:
        return None
    return int(float(match.group(1)))


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: int = 10) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def restart_cloudflared_container(socket_path: str = "/var/run/docker.sock") -> bool:
    """Restart the cloudflared container via the Docker Engine Unix socket."""
    if not os.path.exists(socket_path):
        print("[registrar] docker socket not mounted; cannot restart cloudflared", flush=True)
        return False

    conn = _UnixHTTPConnection(socket_path, timeout=15)
    try:
        filters = urllib.parse.quote(
            json.dumps({"label": ["com.docker.compose.service=cloudflared"]})
        )
        conn.request("GET", f"/containers/json?all=1&filters={filters}")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            print(f"[registrar] docker list failed: HTTP {resp.status}", flush=True)
            return False
        containers = json.loads(body)
        if not containers:
            print("[registrar] cloudflared container not found", flush=True)
            return False

        container_id = containers[0]["Id"]
        conn.request("POST", f"/containers/{container_id}/restart?t=5")
        restart_resp = conn.getresponse()
        restart_resp.read()
        ok = 200 <= restart_resp.status < 300
        if ok:
            print(f"[registrar] restarted cloudflared ({container_id[:12]})", flush=True)
        else:
            print(
                f"[registrar] cloudflared restart failed: HTTP {restart_resp.status}",
                flush=True,
            )
        return ok
    except OSError as exc:
        print(f"[registrar] docker socket error: {exc}", flush=True)
        return False
    finally:
        conn.close()


def compute_next_interval(state: dict[str, Any], config: RegistrarConfig) -> int:
    """Poll fast (15s) on startup/recovery, and slow down (10m) once healthy."""
    if state.get("tunnel_healthy") and int(state.get("consecutive_tunnel_failures") or 0) == 0:
        return config.healthy_interval_seconds
    return config.fast_interval_seconds


def normalize_version(version: str | None) -> str:
    """Strip whitespace and leading 'v'/'V' prefix from version strings."""
    cleaned = (version or "").strip()
    if cleaned.lower().startswith("v"):
        cleaned = cleaned[1:]
    return cleaned


def should_trigger_watchtower(
    local_version: str | None, expected_version: str | None
) -> bool:
    """Return True when Worker expected_version is set and differs from local_version."""
    exp = normalize_version(expected_version)
    loc = normalize_version(local_version)
    if not exp or exp == "dev" or not loc:
        return False
    return loc != exp


def _default_http_get(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "garmincoach-minipc-registrar/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _default_http_request(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> int:
    all_headers = dict(headers)
    all_headers.setdefault("User-Agent", "garmincoach-minipc-registrar/1.0")
    req = urllib.request.Request(url, data=body, headers=all_headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return int(resp.status)


def sync_once(
    state: dict[str, Any],
    config: RegistrarConfig,
    http_get: Callable[[str], str] = _default_http_get,
    http_request: Callable[[str, str, dict[str, str], bytes | None], int] = _default_http_request,
    restart_cloudflared: Callable[[], bool] = restart_cloudflared_container,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Perform one sync tick: register tunnel, heal dead Quick Tunnel, trigger Watchtower, and send heartbeat."""
    next_state = dict(state)
    worker_base = config.worker_url.rstrip("/")
    now = now_fn()

    metrics_text = http_get(config.metrics_url)
    tunnel_url = extract_tunnel_url(metrics_text)
    ha_connections = extract_ha_connections(metrics_text)
    tunnel_assigned = bool(tunnel_url)
    tunnel_healthy = tunnel_assigned and (ha_connections is None or ha_connections > 0)

    if tunnel_url and tunnel_url != next_state.get("last_tunnel_url"):
        payload = json.dumps({"tunnel_url": tunnel_url}).encode("utf-8")
        status_code = http_request(
            "PUT",
            f"{worker_base}/__minipc/register",
            {
                "Authorization": f"Bearer {config.sync_secret}",
                "Content-Type": "application/json",
            },
            payload,
        )
        if 200 <= status_code < 300:
            next_state["last_tunnel_url"] = tunnel_url
            print(f"[registrar] registered tunnel: {tunnel_url}", flush=True)

    worker_status_raw = http_get(f"{worker_base}/__minipc/status")
    worker_status = json.loads(worker_status_raw)
    expected_version = worker_status.get("expected_version")

    local_health_raw = http_get(config.app_health_url)
    local_health = json.loads(local_health_raw)
    local_version = local_health.get("version")
    app_healthy = local_health.get("status") == "ok"

    if should_trigger_watchtower(local_version, expected_version):
        http_request(
            "POST",
            config.watchtower_update_url,
            {"Authorization": f"Bearer {config.watchtower_token}"},
            b"",
        )

    if tunnel_healthy:
        next_state["consecutive_tunnel_failures"] = 0
        next_state["last_error"] = None
        next_state["tunnel_healthy"] = True
    else:
        failures = int(next_state.get("consecutive_tunnel_failures") or 0) + 1
        next_state["consecutive_tunnel_failures"] = failures
        next_state["tunnel_healthy"] = False
        next_state["last_error"] = (
            "no tunnel URL assigned"
            if not tunnel_assigned
            else "cloudflared_tunnel_ha_connections is 0"
        )
        last_restart_ts = float(next_state.get("last_restart_ts") or 0.0)
        cooldown_elapsed = (
            last_restart_ts == 0.0 or (now - last_restart_ts) >= config.restart_cooldown_seconds
        )
        if app_healthy and failures >= config.failure_threshold and cooldown_elapsed:
            if restart_cloudflared():
                next_state["last_restart_ts"] = now
                next_state["last_restart_at"] = _utc_iso(now)
                next_state["restart_count"] = int(next_state.get("restart_count") or 0) + 1
                next_state["consecutive_tunnel_failures"] = 0
                next_state["last_tunnel_url"] = None

    hb_sig = (
        app_healthy,
        tunnel_assigned,
        bool(next_state.get("tunnel_healthy")),
        local_version,
        int(next_state.get("restart_count") or 0),
    )
    last_hb_ts = float(next_state.get("_last_hb_ts") or 0.0)
    should_send_hb = (
        hb_sig != next_state.get("_last_hb_sig")
        or (now - last_hb_ts) >= config.heartbeat_interval_seconds
    )
    if should_send_hb:
        hb_payload = json.dumps(
            {
                "last_seen_at": _utc_iso(now),
                "local_version": local_version,
                "app_healthy": app_healthy,
                "tunnel_assigned": tunnel_assigned,
                "tunnel_healthy": bool(next_state.get("tunnel_healthy")),
                "consecutive_tunnel_failures": int(
                    next_state.get("consecutive_tunnel_failures") or 0
                ),
                "restart_count": int(next_state.get("restart_count") or 0),
                "last_restart_at": next_state.get("last_restart_at"),
                "last_error": next_state.get("last_error"),
            }
        ).encode("utf-8")
        try:
            hb_status = http_request(
                "POST",
                f"{worker_base}/__minipc/heartbeat",
                {
                    "Authorization": f"Bearer {config.sync_secret}",
                    "Content-Type": "application/json",
                },
                hb_payload,
            )
            if 200 <= hb_status < 300:
                next_state["_last_hb_sig"] = hb_sig
                next_state["_last_hb_ts"] = now
        except (urllib.error.URLError, OSError):
            pass

    return next_state


def main() -> None:
    config = RegistrarConfig(
        worker_url=os.environ["WORKER_URL"],
        sync_secret=os.environ["MINIPC_SYNC_SECRET"],
        watchtower_token=os.environ["WATCHTOWER_HTTP_API_TOKEN"],
        metrics_url=os.environ.get(
            "CLOUDFLARED_METRICS_URL", "http://cloudflared:2000/metrics"
        ),
        app_health_url=os.environ.get(
            "APP_HEALTH_URL", "http://app:8000/api/v1/health"
        ),
        watchtower_update_url=os.environ.get(
            "WATCHTOWER_UPDATE_URL", "http://watchtower:8080/v1/update"
        ),
        fast_interval_seconds=int(os.environ.get("SYNC_INTERVAL_SECONDS", "15")),
        healthy_interval_seconds=int(os.environ.get("HEALTHY_INTERVAL_SECONDS", "600")),
        heartbeat_interval_seconds=int(os.environ.get("HEARTBEAT_INTERVAL_SECONDS", "600")),
    )
    state: dict[str, Any] = {"last_tunnel_url": None}
    last_error: str | None = None

    while True:
        try:
            state = sync_once(state=state, config=config)
            if last_error is not None:
                print("[registrar] connection restored", flush=True)
                last_error = None
        except (urllib.error.URLError, json.JSONDecodeError, KeyError, OSError) as exc:
            err_msg = str(exc)
            if err_msg != last_error:
                print(f"[registrar] sync tick error: {err_msg}", flush=True)
                last_error = err_msg
            state["tunnel_healthy"] = False
        time.sleep(compute_next_interval(state, config))


if __name__ == "__main__":
    main()
