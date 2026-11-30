from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

_TUNNEL_REGEX = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com", re.IGNORECASE)


@dataclass(frozen=True)
class RegistrarConfig:
    worker_url: str
    sync_secret: str
    watchtower_token: str
    metrics_url: str = "http://cloudflared:2000/metrics"
    app_health_url: str = "http://app:8000/api/v1/health"
    watchtower_update_url: str = "http://watchtower:8080/v1/update"


def extract_tunnel_url(metrics_text: str) -> str | None:
    """Return the active Quick Tunnel URL from cloudflared Prometheus metrics."""
    for match in _TUNNEL_REGEX.finditer(metrics_text or ""):
        subdomain = match.group(1).lower()
        if subdomain != "api":
            return f"https://{subdomain}.trycloudflare.com"
    return None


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
    state: dict[str, str | None],
    config: RegistrarConfig,
    http_get: Callable[[str], str] = _default_http_get,
    http_request: Callable[[str, str, dict[str, str], bytes | None], int] = _default_http_request,
) -> dict[str, str | None]:
    """Perform one sync tick: register tunnel URL if changed and trigger Watchtower if stale."""
    next_state = dict(state)
    worker_base = config.worker_url.rstrip("/")

    metrics_text = http_get(config.metrics_url)
    tunnel_url = extract_tunnel_url(metrics_text)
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

    if should_trigger_watchtower(local_version, expected_version):
        http_request(
            "POST",
            config.watchtower_update_url,
            {"Authorization": f"Bearer {config.watchtower_token}"},
            b"",
        )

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
    )
    interval_seconds = int(os.environ.get("SYNC_INTERVAL_SECONDS", "15"))
    state: dict[str, str | None] = {"last_tunnel_url": None}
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
        time.sleep(interval_seconds)


if __name__ == "__main__":
    main()
