from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REGISTRAR_PATH = Path(__file__).resolve().parents[3] / "deploy" / "minipc" / "registrar.py"
if not _REGISTRAR_PATH.exists():
    pytest.skip(
        "deploy/minipc/registrar.py not mounted in this container (runs on host/CI)",
        allow_module_level=True,
    )
_spec = importlib.util.spec_from_file_location("minipc_registrar", _REGISTRAR_PATH)
assert _spec and _spec.loader
registrar = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = registrar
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

    def test_extract_ha_connections_parses_prometheus_gauge(self) -> None:
        assert registrar.extract_ha_connections("cloudflared_tunnel_ha_connections 0\n") == 0
        assert registrar.extract_ha_connections("cloudflared_tunnel_ha_connections 4\n") == 4
        assert registrar.extract_ha_connections("other_metric 1\n") is None

    def test_sync_once_restarts_cloudflared_after_three_zero_ha_ticks_with_cooldown(
        self,
    ) -> None:
        calls: list[tuple[str, str, dict[str, str], bytes | None]] = []
        restarts: list[float] = []
        current_time = [1000.0]

        def fake_get(url: str) -> str:
            if "cloudflared:2000/metrics" in url:
                return (
                    'cloudflared_tunnel_ha_connections 0\n'
                    'userHostname="https://dead-tunnel.trycloudflare.com"\n'
                )
            if "/__minipc/status" in url:
                return '{"minipc_configured": true, "expected_version": "1.9.1"}'
            if "app:8000/api/v1/health" in url:
                return '{"status": "ok", "version": "1.9.1"}'
            raise AssertionError(f"Unexpected GET {url}")

        def fake_request(
            method: str, url: str, headers: dict[str, str], body: bytes | None
        ) -> int:
            calls.append((method, url, headers, body))
            return 200

        def fake_restart() -> bool:
            restarts.append(current_time[0])
            return True

        cfg = registrar.RegistrarConfig(
            worker_url="https://garmincoach.noa.workers.dev",
            sync_secret="sync-secret",
            watchtower_token="wt-secret",
            failure_threshold=3,
            restart_cooldown_seconds=90,
        )
        state: dict[str, object] = {"last_tunnel_url": None}

        for _ in range(2):
            state = registrar.sync_once(
                state=state,
                config=cfg,
                http_get=fake_get,
                http_request=fake_request,
                restart_cloudflared=fake_restart,
                now_fn=lambda: current_time[0],
            )
            current_time[0] += 15.0
            assert len(restarts) == 0

        # 3rd consecutive failure triggers restart
        state = registrar.sync_once(
            state=state,
            config=cfg,
            http_get=fake_get,
            http_request=fake_request,
            restart_cloudflared=fake_restart,
            now_fn=lambda: current_time[0],
        )
        assert len(restarts) == 1
        assert state["restart_count"] == 1
        assert state["last_tunnel_url"] is None
        assert registrar.compute_next_interval(state, cfg) == 15

        # Within 90s cooldown: even 3 more failures do NOT restart again
        for _ in range(3):
            current_time[0] += 15.0
            state = registrar.sync_once(
                state=state,
                config=cfg,
                http_get=fake_get,
                http_request=fake_request,
                restart_cloudflared=fake_restart,
                now_fn=lambda: current_time[0],
            )
        assert len(restarts) == 1

    def test_sync_once_throttles_heartbeat_to_ten_minutes_when_healthy(self) -> None:
        calls: list[tuple[str, str, dict[str, str], bytes | None]] = []
        current_time = [2000.0]

        def fake_get(url: str) -> str:
            if "cloudflared:2000/metrics" in url:
                return (
                    'cloudflared_tunnel_ha_connections 4\n'
                    'userHostname="https://live-tunnel.trycloudflare.com"\n'
                )
            if "/__minipc/status" in url:
                return '{"minipc_configured": true, "expected_version": "1.9.1"}'
            if "app:8000/api/v1/health" in url:
                return '{"status": "ok", "version": "1.9.1"}'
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
            heartbeat_interval_seconds=600,
        )
        state: dict[str, object] = {"last_tunnel_url": None}

        # First tick sends heartbeat immediately
        state = registrar.sync_once(
            state=state,
            config=cfg,
            http_get=fake_get,
            http_request=fake_request,
            now_fn=lambda: current_time[0],
        )
        hb_calls = [c for c in calls if c[1].endswith("/__minipc/heartbeat")]
        assert len(hb_calls) == 1
        assert registrar.compute_next_interval(state, cfg) == 600

        # 5 minutes later: still throttled
        current_time[0] += 300.0
        state = registrar.sync_once(
            state=state,
            config=cfg,
            http_get=fake_get,
            http_request=fake_request,
            now_fn=lambda: current_time[0],
        )
        hb_calls = [c for c in calls if c[1].endswith("/__minipc/heartbeat")]
        assert len(hb_calls) == 1

        # 10 minutes after first heartbeat: sends again
        current_time[0] += 300.0
        state = registrar.sync_once(
            state=state,
            config=cfg,
            http_get=fake_get,
            http_request=fake_request,
            now_fn=lambda: current_time[0],
        )
        hb_calls = [c for c in calls if c[1].endswith("/__minipc/heartbeat")]
        assert len(hb_calls) == 2
