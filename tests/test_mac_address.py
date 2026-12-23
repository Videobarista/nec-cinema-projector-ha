"""Tests for the MAC address: the ARP cache lookup and the device page."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nec_cinema import mac_address
from custom_components.nec_cinema.client import NecClient
from custom_components.nec_cinema.const import DOMAIN
from custom_components.nec_cinema.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .conftest import ENTRY_DATA, HOST, SERIAL, FakeProjector

# Made-up, locally administered MAC address.
MAC = "02:00:5e:10:20:30"

ARP_TEXT = (
    "IP address       HW type     Flags       HW address            Mask     Device\n"
    f"{HOST}       0x1         0x2         {MAC.upper()}     *        eth0\n"
    "192.0.2.11       0x1         0x0         00:00:00:00:00:00     *        eth0\n"
    "192.0.2.12       0x1         0x2         ff:ff:ff:ff:ff:ff     *        eth0\n"
    "192.0.2.13       0x1         0x2         not-a-mac             *        eth0\n"
    "192.0.2.14       0x1         0x6         02:00:5e:aa:bb:cc     *        eth0\n"
    "short line\n"
)


def test_parse_arp_table() -> None:
    """Only complete entries with a real MAC address are used."""
    assert mac_address.parse_arp_table(ARP_TEXT) == {
        HOST: MAC,
        "192.0.2.14": "02:00:5e:aa:bb:cc",
    }


def test_lookup_reads_the_cache(tmp_path: Path) -> None:
    """The lookup reads the ARP cache file and finds the address."""
    table = tmp_path / "arp"
    table.write_text(ARP_TEXT)
    with patch.object(mac_address, "ARP_TABLE", table):
        assert mac_address.lookup_mac_address(HOST) == MAC
        assert mac_address.lookup_mac_address("192.0.2.99") is None


def test_lookup_without_a_cache(tmp_path: Path) -> None:
    """A system without /proc/net/arp simply has no MAC address to offer."""
    with patch.object(mac_address, "ARP_TABLE", tmp_path / "missing"):
        assert mac_address.read_arp_table() == {}
        assert mac_address.lookup_mac_address(HOST) is None


def _device(hass: HomeAssistant) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, SERIAL), _entry_id(hass))
    assert device is not None
    return device


def _entry_id(hass: HomeAssistant) -> str:
    return hass.config_entries.async_entries(DOMAIN)[0].entry_id


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, found: str | None
) -> MagicMock:
    """Set the entry up with a projector at HOST and an ARP cache that knows ``found``."""
    entry.add_to_hass(hass)
    with (
        patch.object(NecClient, "peer_address", new_callable=PropertyMock, return_value=HOST),
        patch("custom_components.nec_cinema.lookup_mac_address", return_value=found) as lookup,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return lookup


async def test_mac_address_learned_from_the_arp_cache(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Once the projector answered, its MAC address shows on the device page."""
    lookup = await _setup(hass, mock_config_entry, MAC)
    coordinator = mock_config_entry.runtime_data

    lookup.assert_called_once_with(HOST)
    assert mock_config_entry.data[CONF_MAC] == MAC
    assert (dr.CONNECTION_NETWORK_MAC, MAC) in _device(hass).connections
    # Learning the MAC address is not a settings change: no reload.
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.runtime_data is coordinator


async def test_no_mac_address_in_the_cache(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A projector outside the network segment just shows no MAC address."""
    await _setup(hass, mock_config_entry, None)
    assert CONF_MAC not in mock_config_entry.data
    assert _device(hass).connections == set()


async def test_known_mac_address_is_shown_without_a_lookup(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A MAC address found earlier, by discovery for instance, is used as is."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="NC1200C",
        unique_id=SERIAL,
        data={**ENTRY_DATA, CONF_MAC: MAC},
    )
    lookup = await _setup(hass, entry, "02:00:5e:99:99:99")
    lookup.assert_not_called()
    assert (dr.CONNECTION_NETWORK_MAC, MAC) in _device(hass).connections


async def test_mac_address_shared_with_a_router(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A router that tracks the projector keeps its own device; nothing is merged."""
    router = MockConfigEntry(domain="router")
    router.add_to_hass(hass)
    registry = dr.async_get(hass)
    tracked = registry.async_get_or_create(
        config_entry_id=router.entry_id, connections={(dr.CONNECTION_NETWORK_MAC, MAC)}
    )
    await _setup(hass, mock_config_entry, MAC)

    device = _device(hass)
    assert device.id != tracked.id
    assert (dr.CONNECTION_NETWORK_MAC, MAC) in device.connections
    tracked = registry.async_get(tracked.id)
    assert tracked is not None
    assert tracked.config_entry_id == router.entry_id


async def test_mac_address_that_cannot_be_added(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Where Home Assistant refuses a MAC address another device has, setup goes on."""
    other = dr.async_get(hass)
    collision = dr.DeviceConnectionCollisionError(
        {(dr.CONNECTION_NETWORK_MAC, MAC)}, MagicMock()
    )
    with patch.object(type(other), "async_update_device", side_effect=collision):
        await _setup(hass, mock_config_entry, MAC)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _device(hass).connections == set()
    assert "already registered to another device" in caplog.text
    assert MAC not in caplog.text


async def test_settings_change_still_reloads(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Changed options reload the entry, as before."""
    await _setup(hass, mock_config_entry, None)
    coordinator = mock_config_entry.runtime_data
    hass.config_entries.async_update_entry(mock_config_entry, options={"scan_interval": 20})
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.runtime_data is not coordinator


async def test_diagnostics_hide_the_mac_address(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The MAC address does not end up in a diagnostics file."""
    await _setup(hass, mock_config_entry, MAC)
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert MAC not in str(diagnostics)
    assert MAC.upper() not in str(diagnostics)
