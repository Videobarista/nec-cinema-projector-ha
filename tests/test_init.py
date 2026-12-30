"""Tests for setting up and unloading the Sharp NEC cinema projector integration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.nec_cinema.const import DOMAIN
from custom_components.nec_cinema.coordinator import MAX_THERMAL_SENSORS, clean_device
from custom_components.nec_cinema.diagnostics import async_get_config_entry_diagnostics
from custom_components.nec_cinema.select import MAX_MACRO_LABEL, parse_macros
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from .conftest import HOST, SERIAL, STORAGE_KEY, STORED_DEVICE, FakeDualLampProjector, FakeProjector

COORDINATOR = "custom_components.nec_cinema.coordinator"


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    """Look an entity up by its unique ID, independent of its name."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{SERIAL}_{key}")
    assert entity_id is not None, f"{platform} {key} was not created"
    return entity_id


def _state(hass: HomeAssistant, platform: str, key: str) -> str:
    """Return the state of an entity looked up by its unique ID."""
    state = hass.states.get(_entity_id(hass, platform, key))
    assert state is not None
    return state.state


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add and set up the entry."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_and_unload(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The entry loads, creates the device and its entities, and unloads cleanly."""
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SERIAL), mock_config_entry.entry_id
    )
    assert device is not None
    assert device.model == "NC1200C"
    assert device.serial_number == SERIAL

    assert _state(hass, "media_player", "projector") == STATE_ON
    assert _state(hass, "sensor", "process_status") == "running_light_on"
    assert _state(hass, "binary_sensor", "connectivity") == STATE_ON
    assert float(_state(hass, "sensor", "lamp_watt")) == 1700.0

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED


async def test_never_reached_waits(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A projector that has never answered keeps the entry waiting."""
    projector.online = False
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_offline_setup_from_memory(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    stored_device: dict[str, Any],
) -> None:
    """A projector that answered before is set up while off and shown as off."""
    projector.online = False
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SERIAL), mock_config_entry.entry_id
    )
    assert device is not None
    assert device.model == "NC1200C"

    assert _state(hass, "media_player", "projector") == STATE_OFF
    assert _state(hass, "binary_sensor", "connectivity") == STATE_OFF
    assert _state(hass, "sensor", "process_status") == STATE_UNAVAILABLE
    # The entities match what the projector reported before.
    _entity_id(hass, "sensor", "lamp_watt")
    _entity_id(hass, "sensor", "temperature_0")

    projector.online = True
    await mock_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert not mock_config_entry.runtime_data.set_up_offline
    assert _state(hass, "media_player", "projector") == STATE_ON
    assert _state(hass, "binary_sensor", "connectivity") == STATE_ON
    assert _state(hass, "sensor", "process_status") == "running_light_on"


async def test_goes_offline_while_running(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Losing the projector shows it as off instead of failing.

    The first missed poll keeps the last state; the second one in a row
    shows the projector as off.
    """
    await _setup(hass, mock_config_entry)
    projector.online = False
    await mock_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, "media_player", "projector") == STATE_ON

    await mock_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _state(hass, "media_player", "projector") == STATE_OFF
    assert _state(hass, "binary_sensor", "connectivity") == STATE_OFF
    assert _state(hass, "sensor", "process_status") == STATE_UNAVAILABLE


async def test_actions(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The actions are registered once and reach the projector."""
    await _setup(hass, mock_config_entry)
    media_player = _entity_id(hass, "media_player", "projector")

    for action in ("select_title", "select_macro", "lens_control", "picture_mute"):
        assert hass.services.has_service(DOMAIN, action)

    await hass.services.async_call(
        DOMAIN, "select_macro", {"entity_id": media_player, "macro": 3}, blocking=True
    )
    projector.select_macro.assert_awaited_once_with(3)

    await hass.services.async_call(
        DOMAIN, "select_title", {"entity_id": media_player, "title": 12}, blocking=True
    )
    projector.select_title.assert_awaited_once_with(12)

    await hass.services.async_call(
        DOMAIN,
        "lens_control",
        {"entity_id": media_player, "axis": "zoom", "direction": "minus", "duration": 0.5},
        blocking=True,
    )
    projector.lens_control.assert_awaited_once_with("zoom", 0xFE)

    await hass.services.async_call(
        DOMAIN, "picture_mute", {"entity_id": media_player, "enabled": True}, blocking=True
    )
    projector.picture_mute_on.assert_awaited_once()


async def test_douser_cover(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Closing the douser cover sends the douser command."""
    await _setup(hass, mock_config_entry)
    await hass.services.async_call(
        "cover",
        "close_cover",
        {"entity_id": _entity_id(hass, "cover", "douser")},
        blocking=True,
    )
    projector.douser_close.assert_awaited_once()


async def test_retired_entity_removed(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The light control mode select of earlier versions is cleaned up."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "select", DOMAIN, f"{SERIAL}_light_mode", config_entry=mock_config_entry
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get_entity_id("select", DOMAIN, f"{SERIAL}_light_mode") is None


@pytest.mark.parametrize("light", [True, False])
async def test_light_source_switch(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    light: bool,
) -> None:
    """The Light source switch sets the light control mode."""
    await _setup(hass, mock_config_entry)
    await hass.services.async_call(
        "switch",
        "turn_on" if light else "turn_off",
        {"entity_id": _entity_id(hass, "switch", "light")},
        blocking=True,
    )
    assert projector.mode == (0x01 if light else 0x02)


async def test_lamp_mode_with_lamp_off(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """With the lamp off the lamp mode is sent to the projector."""
    dual_projector.status = 0x0C
    dual_projector.light = False
    await _setup(hass, mock_config_entry)
    lamp_mode = _entity_id(hass, "select", "lamp_mode")
    assert hass.states.get(lamp_mode).state == "dual"

    await hass.services.async_call(
        "select", "select_option", {"entity_id": lamp_mode, "option": "lamp2"}, blocking=True
    )
    dual_projector.set_lamp_mode.assert_awaited_once_with(0x02)


async def test_lamp_mode_with_lamp_lit(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """With a lamp lit the change is not sent; the reason goes to Last command."""
    await _setup(hass, mock_config_entry)
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _entity_id(hass, "select", "lamp_mode"), "option": "lamp1"},
        blocking=True,
    )
    dual_projector.set_lamp_mode.assert_not_awaited()
    assert _state(hass, "sensor", "last_command") == "busy"
    last = hass.states.get(_entity_id(hass, "sensor", "last_command"))
    assert "only be changed while the lamp is off" in last.attributes["message"]


async def test_dual_lamp_entities(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A dual lamp head reports which lamp is lit and the switching lockout."""
    dual_projector.lockout = 42
    await _setup(hass, mock_config_entry)
    assert _state(hass, "binary_sensor", "lamp1_on") == STATE_ON
    assert _state(hass, "binary_sensor", "lamp2_on") == STATE_ON
    assert _state(hass, "sensor", "lamp_lockout") == "42"
    assert _state(hass, "select", "lamp_mode") == "dual"


async def test_light_off_during_lockout(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A light command refused during the lockout is recorded, not raised."""
    await _setup(hass, mock_config_entry)
    dual_projector.lockout = 37
    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": _entity_id(hass, "switch", "light")},
        blocking=True,
    )
    assert dual_projector.mode == 0x01
    assert _state(hass, "sensor", "last_command") == "busy"
    last = hass.states.get(_entity_id(hass, "sensor", "last_command"))
    assert "37 s to go" in last.attributes["message"]


async def test_cooling_bar_after_light_off(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """On a dual lamp head the bar follows the lockout once the lamp is out."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    dual_projector.status, dual_projector.light, dual_projector.lockout = 0x0C, False, 80
    await coordinator.async_refresh()
    assert coordinator.data.cooling_progress == 100
    dual_projector.lockout = 20
    await coordinator.async_refresh()
    assert coordinator.data.cooling_progress == 25
    dual_projector.lockout = 0
    await coordinator.async_refresh()
    assert coordinator.data.cooling_progress == 0


# ---------------------------------------------------------------- hardening


async def test_thermal_sensor_count_is_capped(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A head claiming hundreds of thermal sensors does not get hundreds of entities."""
    projector.thermal_sensor_count = AsyncMock(return_value=200)
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    assert len(mock_config_entry.runtime_data.thermal_names) == MAX_THERMAL_SENSORS
    registry = er.async_get(hass)
    last = f"{SERIAL}_temperature_{MAX_THERMAL_SENSORS - 1}"
    beyond = f"{SERIAL}_temperature_{MAX_THERMAL_SENSORS}"
    assert registry.async_get_entity_id("sensor", DOMAIN, last) is not None
    assert registry.async_get_entity_id("sensor", DOMAIN, beyond) is None


async def test_slow_projector_shows_as_off(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A projector that does not finish answering a poll in time counts as unreachable."""
    await _setup(hass, mock_config_entry)

    async def never() -> dict[str, Any]:
        await asyncio.sleep(3600)
        return {}

    projector.running_status = never
    with patch(f"{COORDINATOR}.POLL_TIMEOUT", 0.2):
        await mock_config_entry.runtime_data.async_refresh()
        await mock_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _state(hass, "media_player", "projector") == STATE_OFF
    assert _state(hass, "binary_sensor", "connectivity") == STATE_OFF


async def test_one_missed_poll_keeps_the_last_state(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A single missed answer does not flip the projector to off.

    An answer in between starts the count again, so only misses in a row
    count.
    """
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data

    projector.online = False
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, "media_player", "projector") == STATE_ON
    assert _state(hass, "binary_sensor", "connectivity") == STATE_ON
    assert _state(hass, "sensor", "process_status") == "running_light_on"

    projector.online = True
    await coordinator.async_refresh()
    projector.online = False
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, "media_player", "projector") == STATE_ON

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, "media_player", "projector") == STATE_OFF
    assert _state(hass, "binary_sensor", "connectivity") == STATE_OFF


async def test_stop_closes_the_connection(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Stopping Home Assistant closes the connection without unloading the entry."""
    await _setup(hass, mock_config_entry)
    client = mock_config_entry.runtime_data.client

    with patch.object(client, "close", AsyncMock()) as close:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

    close.assert_awaited_once()
    assert mock_config_entry.state is ConfigEntryState.LOADED


async def test_stop_listener_removed_on_unload(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """After an unload the stop event no longer touches the old connection."""
    await _setup(hass, mock_config_entry)
    client = mock_config_entry.runtime_data.client
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    with patch.object(client, "close", AsyncMock()) as close:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

    close.assert_not_awaited()


async def test_slow_housekeeping_keeps_the_projector_on(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Housekeeping values that take too long are left for the next round."""

    async def never(count: int) -> list[float | None]:
        await asyncio.sleep(3600)
        return []

    projector.temperatures_legacy = never
    with patch(f"{COORDINATOR}.POLL_TIMEOUT", 0.2):
        await _setup(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _state(hass, "media_player", "projector") == STATE_ON
    assert _state(hass, "sensor", "process_status") == "running_light_on"


async def test_commands_in_a_burst_share_one_refresh(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """One command refreshes at once; a burst is followed by a single refresh."""
    await _setup(hass, mock_config_entry)
    cover = _entity_id(hass, "cover", "douser")
    polls = AsyncMock(side_effect=projector.running_status)
    projector.running_status = polls

    # Shorter than the polling interval, so no regular poll gets in between.
    with patch(f"{COORDINATOR}.REFRESH_COOLDOWN", 5.0):
        for _ in range(5):
            await hass.services.async_call(
                "cover", "close_cover", {"entity_id": cover}, blocking=True
            )
        assert projector.douser_close.await_count == 5
        # The first command was followed by a refresh straight away ...
        assert polls.await_count == 1

        # ... and the other four share one, once the cooldown is over.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert polls.await_count == 2


async def test_damaged_storage_does_not_break_setup(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    stored_device: dict[str, Any],
) -> None:
    """Stored details that cannot be read back are dropped and asked for again."""
    stored_device[STORAGE_KEY]["data"]["device"] = {
        **STORED_DEVICE,
        "sources": {"IMB": "not a number"},
    }
    stored_device[STORAGE_KEY]["data"]["macros"] = ["not", "a", "mapping"]

    projector.online = False
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY

    projector.online = True
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _state(hass, "media_player", "projector") == STATE_ON


def test_clean_device() -> None:
    """Only a complete, well formed stored probe is used."""
    assert clean_device(STORED_DEVICE) == STORED_DEVICE
    assert clean_device(None) is None
    assert clean_device("NC1200C") is None
    assert clean_device({**STORED_DEVICE, "thermal_names": "DMD"}) is None
    assert clean_device({**STORED_DEVICE, "projector_type": [0x0C]}) is None
    assert clean_device({**STORED_DEVICE, "model_subtype": "x"}) is None

    many = clean_device({**STORED_DEVICE, "thermal_names": [f"T{i}" for i in range(500)]})
    assert many is not None
    assert len(many["thermal_names"]) == MAX_THERMAL_SENSORS
    odd = clean_device({**STORED_DEVICE, "lamp_output_kind": "volts"})
    assert odd is not None
    assert odd["lamp_output_kind"] is None
    assert odd["lamp_output_known"] is False


@pytest.mark.parametrize(("kind", "known"), [("watt", True), ("percent", True), (None, False)])
def test_clean_device_from_before_1_18(kind: str | None, known: bool) -> None:
    """A probe stored before 1.18 counts as settled only if it found a lamp output.

    Finding none may have been a head whose lamp was off at the time.
    """
    old = {key: value for key, value in STORED_DEVICE.items() if key != "lamp_output_known"}
    device = clean_device({**old, "lamp_output_kind": kind})
    assert device is not None
    assert device["lamp_output_kind"] == kind
    assert device["lamp_output_known"] is known


def test_parse_macros() -> None:
    """Hand written preset names are checked, not trusted."""
    assert parse_macros("1: Flat, 2: Scope") == {1: "Flat", 2: "Scope"}
    assert parse_macros(None) == {}
    # Not a number, out of range, without a name, or a digit int() cannot read.
    assert parse_macros("x: A, 0: B, 21: C, 3:, \u00b2: D, 4") == {}
    assert parse_macros("5: " + "N" * 500) == {5: "N" * MAX_MACRO_LABEL}


async def test_diagnostics_hide_address_and_serial(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The address and the serial number do not end up in a diagnostics file."""
    await _setup(hass, mock_config_entry)
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    assert diagnostics["model"] == "NC1200C"
    assert diagnostics["state"]["process_status"] == "running_light_on"
    assert HOST not in str(diagnostics)
    assert SERIAL not in str(diagnostics)
