from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_COMPOSE_PATH = (
    Path(__file__).resolve().parents[3]
    / "deploy"
    / "minipc"
    / "docker-compose.minipc.yml"
)
if not _COMPOSE_PATH.exists():
    pytest.skip(
        "deploy/minipc/docker-compose.minipc.yml not mounted in this container (runs on host/CI)",
        allow_module_level=True,
    )

_WATCHTOWER_LABEL = "com.centurylinklabs.watchtower.enable=true"


def _services() -> dict[str, Any]:
    return yaml.safe_load(_COMPOSE_PATH.read_text())["services"]


class TestMinipcComposeWatchtower:
    def test_app_service_when_loaded_has_watchtower_enable_label(self) -> None:
        assert _WATCHTOWER_LABEL in _services()["app"].get("labels", [])

    def test_watchtower_command_when_loaded_selects_by_label(self) -> None:
        assert "--label-enable" in _services()["watchtower"]["command"]

    def test_watchtower_command_when_loaded_has_no_container_name_filter(self) -> None:
        # Compose names containers "<project>-<service>-1", so a positional name
        # such as "app" never matches and Watchtower silently scans 0 containers.
        positional = [
            a for a in _services()["watchtower"]["command"] if not a.startswith("-")
        ]
        assert positional == ["3600"]  # only the --interval value

    @pytest.mark.parametrize("service", ["cloudflared", "registrar", "watchtower"])
    def test_non_app_service_when_loaded_is_not_watchtower_enabled(
        self, service: str
    ) -> None:
        assert _WATCHTOWER_LABEL not in _services()[service].get("labels", [])
