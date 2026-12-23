"""Tests for finding a projector when the user opens "Add integration"."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.nec_cinema import config_flow
from custom_components.nec_cinema.client import NecConnectionError, NecNakError
from custom_components.nec_cinema.const import CONF_PROJECTOR_ID, DEFAULT_NAME, DOMAIN
from custom_components.nec_cinema.search import MAX_TARGETS, async_find_nec_devices, search_targets
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import SelectSelector

from .conftest import ENTRY_DATA, HOST, PORT, SERIAL, FakeProjector

pytestmark = pytest.mark.usefixtures("mock_setup_entry")

# The MAC address prefix of the heads with a made-up rest.
MAC = "00:3a:9d:00:00:01"
_PROBE = "custom_components.nec_cinema.config_flow._probe"
_ADAPTERS = "homeassistant.components.network.async_get_adapters"


async def _open(hass: HomeAssistant) -> ConfigFlowResult:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    return result


def _choices(result: ConfigFlowResult) -> dict[str, str]:
    """Return the label per address in the list, or nothing if there is no list."""
    field = result["data_schema"].schema[CONF_HOST]
    if not isinstance(field, SelectSelector):
        assert field is str
        return {}
    return {option["value"]: option["label"] for option in field.config["options"]}


def _suggested(result: ConfigFlowResult) -> dict[str, Any]:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def _add_by_hand(hass: HomeAssistant, result: ConfigFlowResult) -> None:
    """Type the address in the form that is open; it has to work as it always did."""
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(ENTRY_DATA))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == ENTRY_DATA
    assert result["result"].unique_id == SERIAL


# --- Where to search ---------------------------------------------------------


def test_search_targets_are_the_own_network() -> None:
    """Every address of a normal network, except Home Assistant's own."""
    targets = search_targets(["192.168.7.20/24"])
    assert len(targets) == 253
    assert targets[0] == "192.168.7.1"
    assert targets[-1] == "192.168.7.254"
    assert "192.168.7.20" not in targets


@pytest.mark.parametrize(
    "interface",
    ["8.8.8.8/24", "127.0.0.1/8", "169.254.3.4/16", "fd00::1/64", "nonsense", ""],
)
def test_search_never_leaves_the_private_network(interface: str) -> None:
    """Public, loopback, self-assigned and IPv6 networks are not searched."""
    assert search_targets([interface]) == []


def test_search_is_limited() -> None:
    """A very large network is narrowed down, and the total has a maximum."""
    targets = search_targets(["10.1.2.3/8"])
    assert len(targets) == 253
    assert all(target.startswith("10.1.2.") for target in targets)
    assert len(search_targets([f"10.0.{i}.1/24" for i in range(9)])) == MAX_TARGETS
    twice = search_targets(["192.168.7.20/24", "192.168.7.21/24"])
    assert len(twice) == len(set(twice)) == 252


async def test_find_nec_devices() -> None:
    """One connection attempt per address; the ARP cache tells which ones matter."""
    opened: list[tuple[str, int]] = []

    async def _open_connection(host: str, port: int, **kwargs: Any) -> Any:
        opened.append((host, port))
        if host == "192.168.7.4":  # a device that does answer there is let go at once
            return AsyncMock(), writer
        raise ConnectionRefusedError

    writer = AsyncMock()
    writer.close = lambda: closed.append(True)
    closed: list[bool] = []
    table = {
        "192.168.7.2": MAC,
        "192.168.7.3": "02:00:00:00:00:01",  # another brand
        "192.168.9.9": "00:3a:9d:00:00:09",  # in the cache, but in another network
    }
    with (
        patch.object(asyncio, "open_connection", _open_connection),
        patch("custom_components.nec_cinema.search.read_arp_table", return_value=table),
    ):
        found = await async_find_nec_devices(["192.168.7.1/29"])
    assert found == {"192.168.7.2": MAC}
    assert sorted(opened) == [(f"192.168.7.{i}", 9) for i in range(2, 7)]
    assert closed == [True]


async def test_search_uses_home_assistants_own_networks(
    hass: HomeAssistant, found_devices: AsyncMock
) -> None:
    """The networks come from Home Assistant's settings; switched-off ones are skipped."""

    def _adapter(address: str, enabled: bool) -> dict[str, Any]:
        return {"enabled": enabled, "ipv4": [{"address": address, "network_prefix": 24}]}

    adapters = [_adapter("192.0.2.1", True), _adapter("198.51.100.1", False)]
    with patch(_ADAPTERS, AsyncMock(return_value=adapters)):
        assert _choices(await _open(hass)) == {}
    found_devices.assert_awaited_once_with(["192.0.2.1/24"])


# --- The "Add integration" window --------------------------------------------


async def test_found_projector_is_added_with_one_click(
    hass: HomeAssistant, projector: FakeProjector, found_devices: AsyncMock
) -> None:
    """The projector is in the list by model and already filled in."""
    found_devices.return_value = {HOST: MAC}
    result = await _open(hass)
    assert list(map(str, result["data_schema"].schema)) == [
        CONF_HOST,
        CONF_PORT,
        CONF_NAME,
        CONF_PROJECTOR_ID,
    ]
    assert _choices(result) == {HOST: f"NC1200C - {HOST}"}
    assert _suggested(result) == {CONF_HOST: HOST}
    assert result["description_placeholders"] == {"found": "1"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: HOST})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "NC1200C"
    assert result["data"] == {
        CONF_HOST: HOST,
        CONF_PORT: PORT,
        CONF_NAME: DEFAULT_NAME,
        CONF_PROJECTOR_ID: 0,
        CONF_MAC: MAC,
    }
    assert result["result"].unique_id == SERIAL

    # The next time it is no longer in the list.
    assert _choices(await _open(hass)) == {}


async def test_only_projectors_are_listed(hass: HomeAssistant, found_devices: AsyncMock) -> None:
    """Other NEC devices are left out, and none of them hides a real projector."""
    answers: dict[str, Any] = {
        "192.0.2.1": ("NC900C-A", "24A0000ONE"),
        "192.0.2.2": NecConnectionError("connection refused"),
        "192.0.2.3": NecNakError("refused", (0x00, 0x00)),
        "192.0.2.4": RuntimeError("boom"),
        "192.0.2.5": TimeoutError(),
        "192.0.2.6": (None, None),
    }
    found_devices.return_value = {host: f"00:3a:9d:00:00:0{host[-1]}" for host in answers}

    async def _answer(host: str, port: int, projector_id: int) -> tuple[str | None, str | None]:
        if isinstance(answers[host], Exception):
            raise answers[host]
        return answers[host]

    with patch(_PROBE, _answer):
        result = await _open(hass)
    assert _choices(result) == {
        "192.0.2.1": "NC900C-A - 192.0.2.1",
        "192.0.2.6": f"{DEFAULT_NAME} - 192.0.2.6",
    }
    assert result["description_placeholders"] == {"found": "2"}


async def test_configured_projector_is_not_listed_or_contacted(
    hass: HomeAssistant, found_devices: AsyncMock
) -> None:
    """A head may accept one connection only, so those in use are left alone."""
    MockConfigEntry(
        domain=DOMAIN, unique_id="one", data={**ENTRY_DATA, CONF_HOST: "booth.lan", CONF_MAC: MAC}
    ).add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN, unique_id="two", data={**ENTRY_DATA, CONF_HOST: "192.0.2.2"}
    ).add_to_hass(hass)
    found_devices.return_value = {"192.0.2.1": MAC, "192.0.2.2": "00:3a:9d:00:00:02"}
    with patch(_PROBE, AsyncMock()) as probe:
        assert _choices(await _open(hass)) == {}
    probe.assert_not_awaited()


async def test_configured_projector_recognised_by_serial_number(
    hass: HomeAssistant,
    projector: FakeProjector,
    found_devices: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A projector set up under another address is not offered a second time."""
    mock_config_entry.add_to_hass(hass)
    found_devices.return_value = {"192.0.2.77": MAC}
    assert _choices(await _open(hass)) == {}


async def test_ignored_projector_can_still_be_added(
    hass: HomeAssistant, projector: FakeProjector, found_devices: AsyncMock
) -> None:
    """Ignoring the discovery does not hide a projector the user looks for."""
    MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, source=SOURCE_IGNORE, data={}
    ).add_to_hass(hass)
    found_devices.return_value = {HOST: MAC}
    result = await _open(hass)
    assert _choices(result) == {HOST: f"NC1200C - {HOST}"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: HOST})
    assert result["type"] is FlowResultType.CREATE_ENTRY


# --- Adding by hand keeps working, whatever the search does ------------------


async def test_another_address_can_be_typed(
    hass: HomeAssistant, projector: FakeProjector, found_devices: AsyncMock
) -> None:
    """With a list on the form, an address that is not in it still works."""
    found_devices.return_value = {"192.0.2.50": "00:3a:9d:00:00:50"}
    projector.serial = "24A0000OTHER"
    result = await _open(hass)
    assert _choices(result) == {"192.0.2.50": "NC1200C - 192.0.2.50"}

    # An error keeps what was typed and does not start a new search.
    projector.serial = SERIAL
    projector.online = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(ENTRY_DATA))
    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested(result)[CONF_HOST] == HOST
    assert _choices(result) == {"192.0.2.50": "NC1200C - 192.0.2.50"}
    found_devices.assert_awaited_once()

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**ENTRY_DATA, CONF_HOST: "http://192.0.2.10"}
    )
    assert result["errors"] == {CONF_HOST: "invalid_host"}

    projector.online = True
    await _add_by_hand(hass, result)


async def test_nothing_found(hass: HomeAssistant, projector: FakeProjector) -> None:
    """Without a projector found the form is the plain one."""
    result = await _open(hass)
    assert _choices(result) == {}
    assert _suggested(result) == {}
    assert result["description_placeholders"] == {"found": "0"}
    await _add_by_hand(hass, result)


@pytest.mark.parametrize("error", [RuntimeError("boom"), OSError("no network"), ValueError("bad")])
async def test_failing_search_does_not_block_adding(
    hass: HomeAssistant,
    projector: FakeProjector,
    found_devices: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """A bug or a network without support for the search leaves the plain form."""
    found_devices.side_effect = error
    result = await _open(hass)
    assert _choices(result) == {}
    assert "can still be added by its address" in caplog.text
    await _add_by_hand(hass, result)


async def test_no_network_information_does_not_block_adding(
    hass: HomeAssistant, projector: FakeProjector, found_devices: AsyncMock
) -> None:
    """The same goes when Home Assistant cannot tell which networks it is in."""
    with patch(_ADAPTERS, AsyncMock(side_effect=KeyError("network"))):
        result = await _open(hass)
    found_devices.assert_not_awaited()
    await _add_by_hand(hass, result)


async def test_slow_search_does_not_block_adding(
    hass: HomeAssistant, projector: FakeProjector, found_devices: AsyncMock
) -> None:
    """A search that takes too long is given up on."""

    async def _never(interfaces: list[str]) -> dict[str, str]:
        await asyncio.Event().wait()
        return {}

    found_devices.side_effect = _never
    with patch.object(config_flow, "SEARCH_TIMEOUT", 0.05):
        result = await _open(hass)
    assert _choices(result) == {}
    await _add_by_hand(hass, result)


async def test_silent_device_does_not_hide_the_others(
    hass: HomeAssistant, found_devices: AsyncMock
) -> None:
    """A device that accepts the connection and then says nothing is skipped."""
    found_devices.return_value = {"192.0.2.1": MAC, "192.0.2.2": "00:3a:9d:00:00:02"}

    async def _answer(host: str, port: int, projector_id: int) -> tuple[str, str]:
        if host == "192.0.2.1":
            await asyncio.Event().wait()
        return "NC1200C", SERIAL

    with patch(_PROBE, _answer), patch.object(config_flow, "SEARCH_PROBE_TIMEOUT", 0.05):
        assert _choices(await _open(hass)) == {"192.0.2.2": "NC1200C - 192.0.2.2"}
