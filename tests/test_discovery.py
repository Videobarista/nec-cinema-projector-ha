"""Tests for projectors found on the network (DHCP discovery)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.nec_cinema.client import NecConnectionError, NecNakError
from custom_components.nec_cinema.const import CONF_PROJECTOR_ID, DEFAULT_NAME, DOMAIN
from custom_components.nec_cinema.search import HEAD_MAC_PREFIX
from homeassistant.config_entries import SOURCE_DHCP, SOURCE_IGNORE, SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.loader import async_get_dhcp

from .conftest import ENTRY_DATA, HOST, PORT, SERIAL, FakeProjector

pytestmark = pytest.mark.usefixtures("mock_setup_entry")

# The MAC address prefix of the heads with a made-up rest, and documentation IP
# addresses.
MAC = "00:3a:9d:00:00:01"
NEW_HOST = "192.0.2.20"
OLD_HOST = "192.0.2.30"


def _info(ip: str = HOST, mac: str = MAC) -> DhcpServiceInfo:
    """What Home Assistant's network discovery reports."""
    return DhcpServiceInfo(ip=ip, hostname="nc-series", macaddress=mac.replace(":", ""))


async def _discover(hass: HomeAssistant, info: DhcpServiceInfo) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=info
    )


def _entry(hass: HomeAssistant, **data: object) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="NC1200C", unique_id=SERIAL, data={**ENTRY_DATA, **data}
    )
    entry.add_to_hass(hass)
    return entry


async def test_home_assistant_looks_for_the_heads(hass: HomeAssistant) -> None:
    """The manifest asks Home Assistant for the NEC Platforms prefix and known devices."""
    matchers = [m for m in await async_get_dhcp(hass) if m["domain"] == DOMAIN]
    assert {"domain": DOMAIN, "macaddress": "003A9D*"} in matchers
    assert {"domain": DOMAIN, "registered_devices": True} in matchers
    # The search when adding a projector looks for the same prefix.
    assert HEAD_MAC_PREFIX.replace(":", "").upper() == "003A9D"


def _count_probes(projector: FakeProjector) -> AsyncMock:
    """Wrap the first probe request, so a test can see whether one was sent."""
    probe = AsyncMock(wraps=projector.model_name)
    projector.model_name = probe
    return probe


async def test_discovered_projector_is_offered(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A new head is confirmed by the user and added with its MAC address."""
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"model": "NC1200C", "host": HOST}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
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


@pytest.mark.parametrize(
    "error",
    [NecConnectionError("connection refused"), NecNakError("refused", (0x00, 0x00))],
)
async def test_other_devices_are_not_offered(
    hass: HomeAssistant, projector: FakeProjector, error: Exception
) -> None:
    """A device with a NEC MAC address that does not speak the protocol is left alone."""
    projector.model_name = AsyncMock(side_effect=error)
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_nec_projector"


async def test_unexpected_error_is_not_offered(
    hass: HomeAssistant, projector: FakeProjector, caplog: pytest.LogCaptureFixture
) -> None:
    """A bug while probing a discovered device is logged, not shown as a projector."""
    projector.model_name = AsyncMock(side_effect=RuntimeError("boom"))
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_nec_projector"
    assert "unexpected error while contacting a discovered device" in caplog.text


async def test_known_projector_at_same_address(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A projector that is set up already is not probed again."""
    entry = _entry(hass, mac=MAC)
    probe = _count_probes(projector)
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST
    probe.assert_not_awaited()


async def test_known_projector_follows_new_address(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A head that got a new IP address from DHCP is followed, once it proves itself."""
    entry = _entry(hass, mac=MAC)
    result = await _discover(hass, _info(ip=NEW_HOST))
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.unique_id == SERIAL


async def test_other_head_at_new_address_is_not_followed(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """The new address must answer with this projector's serial number."""
    entry = _entry(hass, mac=MAC)
    projector.serial = "24A0000OTHER"
    result = await _discover(hass, _info(ip=NEW_HOST))
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST


async def test_silent_new_address_is_not_followed(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """Nothing changes when the new address does not answer."""
    entry = _entry(hass, mac=MAC)
    projector.online = False
    result = await _discover(hass, _info(ip=NEW_HOST))
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST


async def test_host_name_is_never_replaced(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A host name typed by the user stays, whatever address it resolves to."""
    entry = _entry(hass, host="projector-1.example", mac=MAC)
    probe = _count_probes(projector)
    result = await _discover(hass, _info(ip=NEW_HOST))
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "projector-1.example"
    probe.assert_not_awaited()


async def test_projector_set_up_by_address_learns_its_mac(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A projector added by hand gets its MAC address from the discovery."""
    entry = _entry(hass)
    probe = _count_probes(projector)
    result = await _discover(hass, _info())
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_MAC] == MAC
    probe.assert_not_awaited()


async def test_projector_recognised_by_serial_number(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A head at an address it no longer had is recognised by its serial number."""
    entry = _entry(hass, host=OLD_HOST)
    result = await _discover(hass, _info(ip=NEW_HOST))
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_MAC] == MAC
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_ignored_projector_stays_ignored(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A projector the user chose to ignore is not offered again."""
    ignored = MockConfigEntry(domain=DOMAIN, unique_id=SERIAL, source=SOURCE_IGNORE, data={})
    ignored.add_to_hass(hass)
    result = await _discover(hass, _info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert ignored.data == {}


async def test_manual_setup_while_discovered(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """Adding a discovered projector by hand works and ends the discovery."""
    result = await _discover(hass, _info())
    assert result["step_id"] == "discovery_confirm"

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(ENTRY_DATA))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SERIAL
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_second_discovery_of_the_same_projector(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """The same head seen twice is offered once."""
    first = await _discover(hass, _info())
    assert first["step_id"] == "discovery_confirm"
    second = await _discover(hass, _info())
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"
