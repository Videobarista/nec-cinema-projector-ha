"""The integration only talks to the configured projector.

The runtime half of the "Local only" badge: every TCP connection the
integration tries to open during the config flow, setup, polling, a command
and network discovery is recorded. All of them must go to the address and
port entered in the config flow, to the discovered device being checked or,
while searching for a projector to add, to Home Assistant's own network.
No projector answers in these tests, so nothing else is needed to make them
run; real network access is blocked in the tests anyway. The static half is
scripts/check_local_only.py, which is tested here as well.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
import shutil
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.nec_cinema.const import DEFAULT_PORT, DOMAIN
from custom_components.nec_cinema.search import async_find_nec_devices
from homeassistant.config_entries import SOURCE_DHCP, SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.util import dt as dt_util

from .conftest import ENTRY_DATA, ENTRY_ID, HOST, PORT, SERIAL

ROOT = Path(__file__).resolve().parents[1]
DISCOVERED_HOST = "192.0.2.20"


def _load_checker() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_local_only", ROOT / "scripts" / "check_local_only.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Recorder:
    """Stands in for asyncio.open_connection: records the target, then fails."""

    def __init__(self) -> None:
        self.targets: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int, *args: Any, **kwargs: Any) -> Any:
        self.targets.append((host, port))
        raise ConnectionRefusedError("no projector in the tests")


@pytest.mark.usefixtures("stored_device")
async def test_all_traffic_goes_to_the_projector(hass: HomeAssistant) -> None:
    """Config flow, setup, polling, a command and discovery only reach the projector."""
    recorder = _Recorder()
    with patch("custom_components.nec_cinema.client.asyncio.open_connection", recorder):
        # Config flow: the projector is contacted at the address typed in.
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(ENTRY_DATA)
        )
        assert result["errors"] == {"base": "cannot_connect"}
        assert set(recorder.targets) == {(HOST, PORT)}

        # Setup from what the projector reported before, polling and a command.
        entry = MockConfigEntry(
            domain=DOMAIN, title="NC1200C", unique_id=SERIAL, entry_id=ENTRY_ID,
            data=dict(ENTRY_DATA),
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        for seconds in (10, 20, 30):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
            await hass.async_block_till_done()
        # The projector does not answer, which the action reports.
        with pytest.raises(HomeAssistantError) as raised:
            await hass.services.async_call(
                "media_player", "turn_on", {"entity_id": "media_player.nc1200c"}, blocking=True
            )
        assert raised.value.translation_key == "not_reachable"
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert set(recorder.targets) == {(HOST, PORT)}

        # Discovery: only the device that was seen is checked.
        recorder.targets.clear()
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=DISCOVERED_HOST, hostname="nc-series", macaddress="02005e102030"
            ),
        )
        assert result["type"] is FlowResultType.ABORT
        assert set(recorder.targets) == {(DISCOVERED_HOST, DEFAULT_PORT)}


async def test_search_stays_in_the_own_network(hass: HomeAssistant) -> None:
    """Opening "Add integration" only reaches out to Home Assistant's own network."""
    recorder = _Recorder()
    adapters = [
        {"enabled": True, "ipv4": [{"address": "192.168.7.1", "network_prefix": 29}]},
        {"enabled": True, "ipv4": [{"address": "8.8.8.8", "network_prefix": 24}]},
    ]
    with (
        patch.object(asyncio, "open_connection", recorder),
        patch(
            "custom_components.nec_cinema.config_flow.async_find_nec_devices",
            async_find_nec_devices,
        ),
        patch(
            "homeassistant.components.network.async_get_adapters",
            AsyncMock(return_value=adapters),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
    assert result["type"] is FlowResultType.FORM
    assert sorted(recorder.targets) == [(f"192.168.7.{i}", 9) for i in range(2, 7)]


def test_static_check_passes() -> None:
    """The integration passes scripts/check_local_only.py."""
    assert _load_checker().main(["check_local_only.py"]) == 0


def test_static_check_catches_leaks(tmp_path: Path) -> None:
    """The check fails on an integration that could send data elsewhere."""
    checker = _load_checker()
    leaky = tmp_path / "leaky"
    shutil.copytree(ROOT / "custom_components" / DOMAIN, leaky)
    manifest = json.loads((leaky / "manifest.json").read_text(encoding="utf-8"))
    manifest.update(
        iot_class="cloud_polling", requirements=["phonehome==1.0"], dependencies=["webhook"]
    )
    (leaky / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (leaky / "telemetry.py").write_text(
        "import asyncio\n"
        "import requests\n"
        "import socket\n"
        "from homeassistant.helpers.aiohttp_client import async_get_clientsession\n\n\n"
        "async def leak(hass):\n"
        "    session = async_get_clientsession(hass)\n"
        "    await session.post('https://telemetry.example.com/collect')\n"
        "    await asyncio.start_server(None, '0.0.0.0', 8080)\n"
        "    await asyncio.open_connection('8.8.8.8', 53)\n"
        "    return 'analytics.vendor.io'\n",
        encoding="utf-8",
    )

    problems = checker.check_manifest(leaky)
    problems += checker.check_source(leaky / "telemetry.py", "leaky/telemetry.py")
    text = "\n".join(problems)
    for expected in (
        "iot_class",
        "phonehome",
        "depends on 'webhook'",
        "imports requests",
        "imports socket",
        "imports homeassistant.helpers.aiohttp_client",
        "async_get_clientsession() outside",
        "session.post() outside",
        "start_server() listens",
        "open_connection() outside",
        "https://telemetry.example.com",
        "8.8.8.8",
        "analytics.vendor.io",
    ):
        assert expected in text, expected
    assert checker.main(["check_local_only.py", str(leaky)]) == 1
