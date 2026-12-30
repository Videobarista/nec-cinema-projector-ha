"""Tests for the probe, the polling and the commands of the coordinator."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.nec_cinema.client import NecConnectionError, NecError, NecNakError
from custom_components.nec_cinema.const import DOMAIN
from custom_components.nec_cinema.coordinator import MAX_ERROR_STRINGS, resolve_model
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import SERIAL, STORAGE_KEY, STORED_DEVICE, FakeDualLampProjector, FakeProjector

UNSUPPORTED = NecNakError("this model does not support the function", (0x00, 0x01))
LOST = NecConnectionError("connection closed by projector")


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    """Look an entity up by its unique ID."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{SERIAL}_{key}")
    assert entity_id is not None, f"{platform} {key} was not created"
    return entity_id


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add and set up the entry."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def no_retry_delay() -> Generator[None]:
    """Retry refused commands without waiting."""
    with patch("custom_components.nec_cinema.coordinator.COMMAND_RETRY_DELAY", 0):
        yield


# ------------------------------------------------------------------ probe


def test_model_from_the_sub_type() -> None:
    """A family is narrowed down to the exact model; unknown heads keep their name."""
    assert resolve_model((0x0C, 0x0C, 0x0F), 0x01, "NC-Series") == "NC1001C+"
    assert resolve_model((0x0C, 0x0C, 0x0F), 0x09, "NC-Series") == "NC1000C series"
    assert resolve_model((0x01, 0x02, 0x03), None, "NC-Series") == "NC-Series"
    assert resolve_model(None, None, "") is None


async def test_probe_without_serial_or_type(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A head that answers neither still sets up, under the name it reports."""
    projector.serial_number = AsyncMock(side_effect=UNSUPPORTED)
    projector.projector_info = AsyncMock(side_effect=UNSUPPORTED)
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert coordinator.serial is None
    assert coordinator.model == "NC-Series"


@pytest.mark.parametrize(
    "method", ["serial_number", "projector_info", "lamp_mode", "thermal_sensor_count"]
)
async def test_connection_lost_during_probe(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    method: str,
) -> None:
    """A connection lost halfway never passes for a head with fewer features."""
    setattr(projector, method, AsyncMock(side_effect=LOST))
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_connection_lost_during_dual_lamp_probe(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The same for the lamp detail request of a dual lamp head."""
    dual_projector.lamp_info_modern = AsyncMock(side_effect=LOST)
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_lamp_detail_probe_refused(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A dual lamp head refusing lamp details is set up without the lamp 2 sensors."""
    dual_projector.lamp_info_modern = AsyncMock(side_effect=UNSUPPORTED)
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.runtime_data.has_lamp2 is False


@pytest.mark.parametrize(
    ("light_power", "lamp_output", "kind"),
    [
        (AsyncMock(return_value=55.0), AsyncMock(side_effect=UNSUPPORTED), "percent"),
        (
            AsyncMock(side_effect=UNSUPPORTED),
            AsyncMock(return_value={"watt": 1700.0, "ampere": 60.0, "volt": 28.3}),
            "watt",
        ),
        (AsyncMock(side_effect=UNSUPPORTED), AsyncMock(side_effect=UNSUPPORTED), None),
        (AsyncMock(side_effect=NecError("short")), AsyncMock(return_value={}), None),
    ],
)
async def test_lamp_output_probe(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    light_power: AsyncMock,
    lamp_output: AsyncMock,
    kind: str | None,
) -> None:
    """A head not in the document's lists is probed for its lamp output command."""
    projector.projector_type = (0x0C, 0x99, 0x0A)
    projector.light_power = light_power
    projector.lamp_output = lamp_output
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.runtime_data.lamp_output_kind == kind


@pytest.mark.parametrize("method", ["light_power", "lamp_output"])
async def test_connection_lost_during_lamp_output_probe(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    method: str,
) -> None:
    """A lost connection aborts the lamp output probe as well."""
    projector.projector_type = (0x0C, 0x99, 0x0A)
    projector.light_power = AsyncMock(side_effect=UNSUPPORTED)
    setattr(projector, method, AsyncMock(side_effect=LOST))
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("side_effect", [UNSUPPORTED, LOST])
async def test_sources_fall_back_to_the_defaults(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    side_effect: Exception,
) -> None:
    """Without a terminal list the documented default ports are offered."""
    projector.available_ports = AsyncMock(side_effect=side_effect)
    await _setup(hass, mock_config_entry)
    if side_effect is LOST:
        assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
        return
    assert mock_config_entry.runtime_data.source_map


async def test_modern_thermal_sensors(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Newer heads name their sensors; a name that cannot be read is numbered."""
    projector.thermal_sensor_count = AsyncMock(return_value=3)
    projector.thermal_sensor_name = AsyncMock(
        side_effect=["Exhaust", UNSUPPORTED, "DMD-B"]
    )
    projector.temperature_modern = AsyncMock(side_effect=[40.5, UNSUPPORTED, 31.0])
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    assert coordinator.thermal_names == ["Exhaust", "Sensor 2", "DMD-B"]
    assert coordinator.data.temperatures == {"Exhaust": 40.5, "Sensor 2": None, "DMD-B": 31.0}


async def test_connection_lost_reading_a_sensor_name(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A lost connection while naming the sensors aborts the probe."""
    projector.thermal_sensor_count = AsyncMock(return_value=2)
    projector.thermal_sensor_name = AsyncMock(side_effect=LOST)
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_head_without_temperatures(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A head with neither temperature command gets no temperature sensors."""
    projector.projector_type = (0x0C, 0x99, 0x0A)
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    assert coordinator.thermal_names == []
    assert coordinator.data.temperatures == {}


# ------------------------------------------------------- offline and back


@pytest.mark.usefixtures("stored_device")
async def test_back_with_the_same_capabilities(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A projector set up from memory that answers again just carries on."""
    projector.online = False
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    assert coordinator.set_up_offline

    projector.online = True
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await coordinator.async_refresh()
    reload.assert_not_called()
    assert not coordinator.set_up_offline


@pytest.mark.usefixtures("stored_device")
async def test_back_with_other_capabilities(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A projector that reports something else than last time is reloaded."""
    projector.online = False
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data

    projector.online = True
    projector.thermal_sensor_count = AsyncMock(return_value=1)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await coordinator.async_refresh()
    reload.assert_called_once_with(mock_config_entry.entry_id)


@pytest.mark.usefixtures("stored_device")
async def test_back_but_the_probe_fails(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A probe that fails after coming back keeps what was known, and tries again."""
    projector.online = False
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data

    projector.online = True
    projector.serial_number = AsyncMock(side_effect=LOST)
    await coordinator.async_refresh()
    assert coordinator.set_up_offline
    assert coordinator.model == "NC1200C"
    assert coordinator.data.available


# ----------------------------------------------------------------- polling


async def test_refused_status_requests_are_skipped(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A status request the head refuses leaves that value unknown, the rest is read."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.light_mode = AsyncMock(side_effect=UNSUPPORTED)
    projector.lamp_output = AsyncMock(side_effect=UNSUPPORTED)
    projector.mute_status = AsyncMock(side_effect=UNSUPPORTED)
    await coordinator.async_refresh()
    assert coordinator.data.available
    assert coordinator.data.light_mode == "unknown_mode"
    assert coordinator.data.douser_closed is None
    assert coordinator.data.lamp_watt is None
    assert coordinator.data.title_name == "2D Flat"


async def test_housekeeping_failures(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Lamp, error and temperature requests that fail are only logged at debug level."""
    projector.light_hours_legacy = AsyncMock(side_effect=NecError("short"))
    projector.error_numbers = AsyncMock(side_effect=UNSUPPORTED)
    projector.temperatures_legacy = AsyncMock(side_effect=NecError("short"))
    await _setup(hass, mock_config_entry)
    data = mock_config_entry.runtime_data.data
    assert data.available
    assert data.light_hours is None
    assert data.errors == []
    assert data.temperatures == {}


async def test_wrong_lamp_command_family_switches_over(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A head refusing the lamp hours request in use gets the other one next time."""
    projector.light_hours_legacy = AsyncMock(side_effect=UNSUPPORTED)
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.runtime_data.light_hours_detailed is True


async def test_light_power_failure(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A light output reading that fails later leaves the value empty."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    assert coordinator.data.light_power == 98.7
    dual_projector.light_power = AsyncMock(side_effect=NecError("short"))
    coordinator._poll_count = 0
    await coordinator.async_refresh()
    assert coordinator.data.light_power is None


async def test_error_messages(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Errors are read as text, a few of them, with a count of the rest."""
    codes = list(range(400, 400 + MAX_ERROR_STRINGS + 2))
    projector.error_numbers = AsyncMock(return_value=codes)
    projector.error_string = AsyncMock(
        side_effect=[UNSUPPORTED] + [f"Fault {code}" for code in codes[1:]]
    )
    await _setup(hass, mock_config_entry)
    errors = mock_config_entry.runtime_data.data.errors
    assert errors[0] == "Error 400"
    assert errors[1] == "Fault 401"
    assert errors[-1] == "... and 2 more"
    assert len(errors) == MAX_ERROR_STRINGS + 1
    assert hass.states.get(_entity_id(hass, "binary_sensor", "problem")).state == STATE_ON


# ------------------------------------------------------------- start dark


async def test_start_dark_in_standby(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """With Start dark on, forced off is put back whenever standby cleared it."""
    projector.status, projector.power, projector.light = 0x00, False, False
    await _setup(hass, mock_config_entry)
    start_dark = _entity_id(hass, "switch", "start_dark")
    await hass.services.async_call("switch", "turn_on", {"entity_id": start_dark}, blocking=True)
    assert hass.states.get(start_dark).state == STATE_ON

    projector.mode = 0x00
    await mock_config_entry.runtime_data.async_refresh()
    assert projector.mode == 0x02

    await hass.services.async_call("switch", "turn_off", {"entity_id": start_dark}, blocking=True)
    assert hass.states.get(start_dark).state == STATE_OFF


async def test_start_dark_during_power_up(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """During a power-up only the projector's own default is overruled."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    await coordinator.async_set_start_dark(True)

    projector.status, projector.mode = 0x02, 0x00
    await coordinator.async_refresh()
    assert projector.mode == 0x02

    # Forced on means someone asked for light: left alone.
    projector.mode = 0x01
    await coordinator.async_refresh()
    assert projector.mode == 0x01

    # Once running, the lamp is left to the Light source switch.
    projector.status, projector.mode = 0x04, 0x00
    await coordinator.async_refresh()
    assert projector.mode == 0x00


async def test_start_dark_refused(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A head refusing forced off in standby is tried again next poll."""
    projector.status, projector.power, projector.light, projector.mode = 0x00, False, False, 0
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    await coordinator.async_set_start_dark(True)
    projector.set_light_mode = AsyncMock(side_effect=UNSUPPORTED)
    await coordinator.async_refresh()
    assert coordinator.data.light_mode != "off"


async def test_power_on_dark(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A power-on from standby with Start dark sets forced off first, best effort."""
    projector.status, projector.power, projector.light = 0x00, False, False
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    await coordinator.async_set_start_dark(True)
    media_player = _entity_id(hass, "media_player", "projector")

    projector.set_light_mode = AsyncMock(side_effect=UNSUPPORTED)
    await hass.services.async_call(
        "media_player", "turn_on", {"entity_id": media_player}, blocking=True
    )
    projector.set_light_mode.assert_awaited_with(0x02)
    projector.power_on.assert_awaited_once()


async def test_light_command_takes_over_until_shutdown(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A refused light command does not leave Start dark switched off."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.set_light_mode = AsyncMock(side_effect=NecError("no matching response"))
    with pytest.raises(NecError):
        await coordinator.async_set_light(True)
    assert coordinator._light_override is False


# ---------------------------------------------------------------- commands


async def test_held_command_waits_through_ignition(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """While the head is still igniting a held command stays held."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.status = 0x02
    await coordinator.async_refresh()
    projector.douser_open.side_effect = NecNakError("setting not possible", (0x02, 0x03))
    await coordinator.async_send("douser_open")
    await coordinator.async_refresh()
    assert coordinator.pending_actions == ["douser_open"]


async def test_douser_state_after_held_command(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The douser state read after a held command may fail; the poll carries on."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.status = 0x02
    await coordinator.async_refresh()
    projector.douser_open.side_effect = NecNakError("setting not possible", (0x02, 0x03))
    await coordinator.async_send("douser_open")

    projector.douser_open.side_effect = None
    projector.status = 0x04
    projector.mute_status = AsyncMock(
        side_effect=[{"douser_closed": True, "picture_mute": False}, UNSUPPORTED]
    )
    await coordinator.async_refresh()
    assert coordinator.pending_actions == []
    projector.douser_open.assert_awaited()


async def test_lockout_unreadable(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """When the lockout cannot be read the refusal is treated as an ordinary busy one."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    dual_projector.status = 0x02
    await coordinator.async_refresh()
    dual_projector.power_off.side_effect = NecNakError("setting not possible", (0x02, 0x03))
    with patch.object(
        dual_projector, "running_status", AsyncMock(side_effect=NecError("short"))
    ), pytest.raises(NecNakError):
        await coordinator.async_send("power_off")
    assert coordinator.last_command["outcome"] == "busy"


async def test_shutdown_cancels_the_waiting_refresh(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A refresh waiting for the cooldown is cancelled at shutdown."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    with patch("custom_components.nec_cinema.coordinator.REFRESH_COOLDOWN", 60):
        await coordinator.async_send("power_on")
        await coordinator.async_send("power_on")
    assert coordinator._trailing_refresh is not None
    await coordinator.async_shutdown()
    assert coordinator._trailing_refresh is None


# -------------------------------------------------------- other entities


async def test_switches_and_buttons(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Picture mute, the douser switch and the lens buttons reach the projector."""
    await _setup(hass, mock_config_entry)
    registry = er.async_get(hass)
    douser_switch = _entity_id(hass, "switch", "douser_open")
    registry.async_update_entity(douser_switch, disabled_by=None)
    forget = _entity_id(hass, "button", "forget_macros")
    registry.async_update_entity(forget, disabled_by=None)
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    picture_mute = _entity_id(hass, "switch", "picture_mute")
    await hass.services.async_call("switch", "turn_on", {"entity_id": picture_mute}, blocking=True)
    projector.picture_mute_on.assert_awaited_once()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": picture_mute}, blocking=True
    )
    projector.picture_mute_off.assert_awaited_once()

    assert hass.states.get(douser_switch).state == STATE_ON
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": douser_switch}, blocking=True
    )
    projector.douser_close.assert_awaited_once()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": douser_switch}, blocking=True
    )
    projector.douser_open.assert_awaited_once()

    await hass.services.async_call(
        "button", "press", {"entity_id": _entity_id(hass, "button", "lens_zoom_plus")},
        blocking=True,
    )
    projector.lens_control.assert_awaited_once_with("zoom", 0x03)

    coordinator = mock_config_entry.runtime_data
    assert coordinator.learned_macros == {1: "2D Flat"}
    await hass.services.async_call("button", "press", {"entity_id": forget}, blocking=True)
    assert coordinator.learned_macros == {}


async def test_unsupported_lamp_sensors_removed(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Lamp output sensors this head cannot feed are removed from the registry."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, f"{SERIAL}_lamp_watt", config_entry=mock_config_entry
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_lamp_watt") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_light_power")


# ------------------------------------------------- lamp output, lamp off at setup

BUSY = NecNakError("setting not possible right now", (0x02, 0x03))
UNKNOWN_HEAD = (0x0C, 0x99, 0x0A)


def _register(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> None:
    """Put a sensor in the registry, as an earlier version would have left it."""
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{SERIAL}_{key}", config_entry=entry
    )


def _registered(hass: HomeAssistant, key: str) -> bool:
    """Whether a sensor is still in the registry."""
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_{key}") is not None


async def test_lamp_off_at_setup_keeps_the_light_output(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A head refusing both lamp output requests with its lamp off keeps its sensor.

    The refusal may only mean the lamp is off. Once the lamp is lit the head
    answers, and the entry is reloaded so the Light output sensor works again.
    """
    dual_projector.light = False
    dual_projector.light_power = AsyncMock(side_effect=UNSUPPORTED)
    dual_projector.lamp_output = AsyncMock(side_effect=UNSUPPORTED)
    _register(hass, mock_config_entry, "light_power")
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data
    assert coordinator.lamp_output_kind is None
    assert coordinator.lamp_output_known is False
    assert _registered(hass, "light_power")

    # Lit now: the head answers, the entry reloads and the sensor is back.
    dual_projector.light = True
    del dual_projector.light_power
    coordinator._poll_count = 0
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert coordinator.lamp_output_kind == "percent"
    assert coordinator.lamp_output_known is True
    state = hass.states.get(_entity_id(hass, "sensor", "light_power"))
    assert state is not None
    assert state.state == "98.7"


@pytest.mark.parametrize(("serial", "kind"), [(SERIAL, "percent"), ("OTHER", None)])
async def test_lamp_off_at_setup_keeps_what_was_answered_before(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    serial: str,
    kind: str | None,
) -> None:
    """With the lamp off, the lamp output this same head answered last time is kept.

    A stored answer of another head, by its serial number, is not used.
    """
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORAGE_KEY,
        "data": {
            "device": {
                **STORED_DEVICE,
                "serial": serial,
                "projector_type": list(UNKNOWN_HEAD),
                "lamp_output_kind": "percent",
                "lamp_output_known": True,
            },
        },
    }
    projector.projector_type = UNKNOWN_HEAD
    projector.light = False
    projector.lamp_output = AsyncMock(side_effect=UNSUPPORTED)
    _register(hass, mock_config_entry, "light_power")
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data
    assert coordinator.lamp_output_kind == kind
    assert coordinator.lamp_output_known is (kind is not None)
    assert _registered(hass, "light_power")


async def test_refused_with_the_lamp_lit_is_not_supported(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Both requests refused outright while the lamp is lit: the head has neither.

    That is settled during setup, so the leftover sensors go without a reload.
    """
    projector.projector_type = UNKNOWN_HEAD
    projector.lamp_output = AsyncMock(side_effect=UNSUPPORTED)
    _register(hass, mock_config_entry, "light_power")
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data
    assert coordinator.lamp_output_kind is None
    assert coordinator.lamp_output_known is True
    assert not _registered(hass, "light_power")
    reload.assert_not_called()


async def test_settled_later_as_not_supported(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Settling on "not supported" after setup removes the leftovers, no reload needed."""
    projector.projector_type = UNKNOWN_HEAD
    projector.light = False
    projector.lamp_output = AsyncMock(side_effect=UNSUPPORTED)
    _register(hass, mock_config_entry, "light_power")
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = mock_config_entry.runtime_data
    assert _registered(hass, "light_power")

    projector.light = True
    coordinator._poll_count = 0
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await coordinator.async_refresh()
    assert coordinator.lamp_output_known is True
    assert not _registered(hass, "light_power")
    reload.assert_not_called()


@pytest.mark.parametrize("refusal", [BUSY, NecError("short")])
async def test_busy_with_the_lamp_lit_stays_undecided(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    refusal: Exception,
) -> None:
    """A head that is busy, or answers garbled, is asked again on a later poll."""
    projector.projector_type = UNKNOWN_HEAD
    projector.light_power = AsyncMock(side_effect=UNSUPPORTED)
    projector.lamp_output = AsyncMock(side_effect=refusal)
    _register(hass, mock_config_entry, "light_power")
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data
    assert coordinator.lamp_output_known is False
    assert _registered(hass, "light_power")
    asked = projector.lamp_output.await_count
    coordinator._poll_count = 0
    await coordinator.async_refresh()
    assert projector.lamp_output.await_count == asked + 1
