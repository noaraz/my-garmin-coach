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
