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
