"""Tests for the Silver and Gold rules: errors, reconfigure, icons and translations."""

from __future__ import annotations

from collections.abc import Generator
import importlib
import json
from pathlib import Path
import re
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry
import yaml

from custom_components.nec_cinema.client import NecConnectionError, NecError, NecNakError
from custom_components.nec_cinema.const import CONF_PROJECTOR_ID, DOMAIN
from custom_components.nec_cinema.select import NecMacroSelect
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .conftest import HOST, PORT, SERIAL, FakeDualLampProjector, FakeProjector

INTEGRATION = Path(__file__).parent.parent / "custom_components" / "nec_cinema"
NEW_HOST = "192.0.2.20"
BUSY = (0x02, 0x03)


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    """Look an entity up by its unique ID."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{SERIAL}_{key}")
    assert entity_id is not None, f"{platform} {key} was not created"
    return entity_id


def _last_command(hass: HomeAssistant) -> Any:
    """Return the state of the Last command sensor."""
    return hass.states.get(_entity_id(hass, "sensor", "last_command"))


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


async def _open_douser(hass: HomeAssistant) -> None:
    """Open the douser through the cover entity."""
    await hass.services.async_call(
        "cover", "open_cover", {"entity_id": _entity_id(hass, "cover", "douser")}, blocking=True
    )


# ------------------------------------------------------------ action errors


async def test_unreachable_projector_raises(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A command to a projector that does not answer is reported, translated."""
    await _setup(hass, mock_config_entry)
    projector.douser_open.side_effect = NecConnectionError("connection closed by projector")
    with pytest.raises(HomeAssistantError) as raised:
        await _open_douser(hass)
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "not_reachable"
    assert raised.value.translation_placeholders == {"name": "NC1200C"}
    assert _last_command(hass).state == "failed"


async def test_refused_command_raises(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A command the projector refuses outright is reported with its reason."""
    await _setup(hass, mock_config_entry)
    projector.douser_open.side_effect = NecNakError(
        "this model does not support the function", (0x00, 0x01)
    )
    with pytest.raises(HomeAssistantError) as raised:
        await _open_douser(hass)
    assert raised.value.translation_key == "command_refused"
    assert raised.value.translation_placeholders["reason"] == (
        "this model does not support the function"
    )
    assert _last_command(hass).state == "refused"


async def test_locked_control_raises(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Refused while running means manual control is locked: reported, not retried."""
    await _setup(hass, mock_config_entry)
    projector.douser_open.side_effect = NecNakError("setting not possible", BUSY)
    with pytest.raises(HomeAssistantError) as raised:
        await _open_douser(hass)
    assert raised.value.translation_key == "control_locked"
    assert projector.douser_open.await_count == 1
    assert _last_command(hass).state == "locked"


async def test_failed_command_raises(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A broken answer is reported as a failed command."""
    await _setup(hass, mock_config_entry)
    projector.douser_open.side_effect = NecError("no matching response")
    with pytest.raises(HomeAssistantError) as raised:
        await _open_douser(hass)
    assert raised.value.translation_key == "command_failed"
    assert raised.value.translation_placeholders["reason"] == "no matching response"


async def test_busy_projector_does_not_raise(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A command put off while the head ignites is recorded, not raised or logged."""
    await _setup(hass, mock_config_entry)
    projector.status = 0x02
    await mock_config_entry.runtime_data.async_refresh()
    projector.power_off.side_effect = NecNakError("setting not possible", BUSY)

    await hass.services.async_call(
        "media_player",
        "turn_off",
        {"entity_id": _entity_id(hass, "media_player", "projector")},
        blocking=True,
    )
    assert projector.power_off.await_count == 4
    assert _last_command(hass).state == "busy"
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


async def test_held_command_is_applied_once_running(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A douser command refused during ignition is held and applied once running."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.status = 0x02
    await coordinator.async_refresh()
    projector.douser_open.side_effect = NecNakError("setting not possible", BUSY)

    await _open_douser(hass)
    assert _last_command(hass).state == "held"
    assert coordinator.pending_actions == ["douser_open"]

    projector.douser_open.side_effect = None
    projector.status = 0x04
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.pending_actions == []
    assert _last_command(hass).state == "ok"
    assert "applied once the projector was ready" in _last_command(hass).attributes["message"]


async def test_held_command_dropped_on_shutdown(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A held douser command is dropped when the projector shuts down instead."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.status = 0x02
    await coordinator.async_refresh()
    projector.douser_open.side_effect = NecNakError("setting not possible", BUSY)
    await _open_douser(hass)

    projector.status = 0x05
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.pending_actions == []
    assert _last_command(hass).state == "skipped"


async def test_held_command_gives_up_after_a_while(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A held command that waited too long is dropped, not sent."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.status = 0x02
    await coordinator.async_refresh()
    projector.douser_open.side_effect = NecNakError("setting not possible", BUSY)
    await _open_douser(hass)

    projector.douser_open.reset_mock()
    projector.status = 0x04
    with patch("custom_components.nec_cinema.coordinator.PENDING_TIMEOUT", -1):
        await coordinator.async_refresh()
    projector.douser_open.assert_not_awaited()
    assert "stayed busy" in _last_command(hass).attributes["message"]


async def test_held_command_still_refused(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A held command the running projector still refuses is recorded as refused."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    projector.status = 0x02
    await coordinator.async_refresh()
    projector.douser_open.side_effect = NecNakError("setting not possible", BUSY)
    await _open_douser(hass)

    projector.douser_open.side_effect = NecNakError("not supported", (0x00, 0x01))
    projector.status = 0x04
    await coordinator.async_refresh()
    assert coordinator.pending_actions == []
    assert _last_command(hass).state == "refused"


async def test_douser_while_cooling_is_skipped(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Closing the douser while cooling is not needed: the projector does it."""
    await _setup(hass, mock_config_entry)
    projector.status = 0x05
    await mock_config_entry.runtime_data.async_refresh()
    projector.douser_close.side_effect = NecNakError("setting not possible", BUSY)

    await hass.services.async_call(
        "cover", "close_cover", {"entity_id": _entity_id(hass, "cover", "douser")}, blocking=True
    )
    assert _last_command(hass).state == "skipped"
    assert "closes the douser by itself" in _last_command(hass).attributes["message"]


async def test_lamp_mode_during_lockout_is_not_sent(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Right after putting the lamp out, the lamp mode waits for the lockout."""
    dual_projector.status, dual_projector.light, dual_projector.lockout = 0x0C, False, 30
    await _setup(hass, mock_config_entry)
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _entity_id(hass, "select", "lamp_mode"), "option": "lamp1"},
        blocking=True,
    )
    dual_projector.set_lamp_mode.assert_not_awaited()
    assert _last_command(hass).state == "busy"
    assert "30 s to go" in _last_command(hass).attributes["message"]


async def test_unknown_source_is_a_validation_error(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A source the projector does not have is the caller's mistake."""
    await _setup(hass, mock_config_entry)
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            "media_player",
            "select_source",
            {"entity_id": _entity_id(hass, "media_player", "projector"), "source": "HDMI 9"},
            blocking=True,
        )
    assert raised.value.translation_key == "unknown_source"
    projector.select_port.assert_not_awaited()

    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": _entity_id(hass, "media_player", "projector"), "source": "IMB"},
        blocking=True,
    )
    projector.select_port.assert_awaited_once_with(0x3B)


async def test_unknown_macro_is_a_validation_error(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A macro name nobody taught the integration cannot be pressed."""
    await _setup(hass, mock_config_entry)
    select = NecMacroSelect(mock_config_entry.runtime_data, mock_config_entry)
    with pytest.raises(ServiceValidationError) as raised:
        await select.async_select_option("Scope 3D")
    assert raised.value.translation_key == "unknown_macro"

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _entity_id(hass, "select", "macro"), "option": "2D Flat"},
        blocking=True,
    )
    projector.select_macro.assert_awaited_once_with(1)


async def test_never_reached_reason_is_translated(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """A projector that never answered keeps waiting, with a translated reason."""
    projector.online = False
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_config_entry.error_reason_translation_key == "never_reached"


# --------------------------------------------------------------- reconfigure


async def test_reconfigure_to_a_new_address(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """The same projector at a new address: saved, reloaded, entities kept."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, data={**mock_config_entry.data, CONF_MAC: "00:3a:9d:00:00:01"}
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    douser = _entity_id(hass, "cover", "douser")

    result = await mock_config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: f" {NEW_HOST} ", CONF_PORT: PORT, CONF_PROJECTOR_ID: 0}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data[CONF_HOST] == NEW_HOST
    assert mock_config_entry.data[CONF_MAC] == "00:3a:9d:00:00:01"
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.runtime_data.client._host == NEW_HOST
    assert _entity_id(hass, "cover", "douser") == douser


async def test_reconfigure_to_another_projector(
    hass: HomeAssistant, projector: FakeProjector, mock_config_entry: MockConfigEntry
) -> None:
    """Another head at the new address is refused; nothing changes."""
    await _setup(hass, mock_config_entry)
    result = await mock_config_entry.start_reconfigure_flow(hass)
    projector.serial = "24A0000OTHER"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: NEW_HOST, CONF_PORT: PORT, CONF_PROJECTOR_ID: 0}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_projector"
    assert mock_config_entry.data[CONF_HOST] == HOST


async def test_reconfigure_without_serial(
    hass: HomeAssistant, projector: FakeProjector
) -> None:
    """A projector set up without a serial number cannot be checked at a new address."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="NC1200C",
        unique_id=f"{HOST}:{PORT}",
        data={CONF_HOST: HOST, CONF_PORT: PORT, CONF_PROJECTOR_ID: 0},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_serial"


@pytest.mark.parametrize(
    ("side_effect", "host", "error"),
    [
        (None, "http://192.0.2.20/", {CONF_HOST: "invalid_host"}),
        (NecError("cannot connect"), NEW_HOST, {"base": "cannot_connect"}),
        (NecNakError("refused", (0x00, 0x01)), NEW_HOST, {"base": "refused"}),
        (RuntimeError("bug"), NEW_HOST, {"base": "unknown"}),
    ],
)
async def test_reconfigure_errors(
    hass: HomeAssistant,
    projector: FakeProjector,
    mock_config_entry: MockConfigEntry,
    side_effect: Exception | None,
    host: str,
    error: dict[str, str],
) -> None:
    """Problems at the new address keep the form open with what was typed."""
    await _setup(hass, mock_config_entry)
    result = await mock_config_entry.start_reconfigure_flow(hass)
    if side_effect is not None:
        projector.model_name = AsyncMock(side_effect=side_effect)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: host, CONF_PORT: PORT, CONF_PROJECTOR_ID: 0}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == error
    assert mock_config_entry.data[CONF_HOST] == HOST

    # Once the projector answers, the same form saves the address.
    projector.model_name = AsyncMock(return_value="NC-Series")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: NEW_HOST, CONF_PORT: PORT, CONF_PROJECTOR_ID: 0}
    )
    assert result["reason"] == "reconfigure_successful"


# ------------------------------------------------- platforms, icons, strings


@pytest.mark.parametrize(
    "platform",
    ["binary_sensor", "button", "cover", "media_player", "select", "sensor", "switch"],
)
def test_parallel_updates(platform: str) -> None:
    """Every platform says how many updates may run at once."""
    module = importlib.import_module(f"custom_components.nec_cinema.{platform}")
    assert module.PARALLEL_UPDATES == 0


async def test_light_sensors_have_the_light_class(
    hass: HomeAssistant,
    dual_projector: FakeDualLampProjector,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The lit sensors use the light device class."""
    await _setup(hass, mock_config_entry)
    for key in ("light_on", "lamp1_on", "lamp2_on"):
        state = hass.states.get(_entity_id(hass, "binary_sensor", key))
        assert state.attributes["device_class"] == BinarySensorDeviceClass.LIGHT


def _load(name: str) -> dict[str, Any]:
    """Read a JSON file of the integration."""
    return json.loads((INTEGRATION / name).read_text())


def test_icons_match_translations_and_actions() -> None:
    """Icons are set in icons.json for existing entities and every action; none in code."""
    icons = _load("icons.json")
    strings = _load("strings.json")
    for platform, keys in icons["entity"].items():
        assert set(keys) <= set(strings["entity"][platform]), platform
    services = yaml.safe_load((INTEGRATION / "services.yaml").read_text())
    assert set(icons["services"]) == set(services)
    for path in INTEGRATION.glob("*.py"):
        assert "_attr_icon" not in path.read_text(), path.name


def test_every_raised_error_is_translated() -> None:
    """Each translation key used in the code has a message, in English and Dutch."""
    used: set[str] = set()
    for path in INTEGRATION.glob("*.py"):
        used |= set(re.findall(r'translation_key="(\w+)"', path.read_text()))
        used |= set(re.findall(r'key, placeholders = "(\w+)"', path.read_text()))
    assert used
    english = _load("strings.json")["exceptions"]
    dutch = _load("translations/nl.json")["exceptions"]
    assert used <= set(english)
    assert set(english) == set(dutch)
    for key, value in english.items():
        found = set(re.findall(r"{(\w+)}", value["message"]))
        assert found == set(re.findall(r"{(\w+)}", dutch[key]["message"])), key


def test_translations_complete() -> None:
    """The English file is strings.json, and Dutch has every key."""

    def keys(data: dict[str, Any], prefix: str = "") -> set[str]:
        found = set()
        for key, value in data.items():
            found.add(prefix + key)
            if isinstance(value, dict):
                found |= keys(value, f"{prefix}{key}.")
        return found

    def resolve(data: Any) -> Any:
        """Replace the references strings.json uses to avoid duplicate texts."""
        if isinstance(data, dict):
            return {key: resolve(value) for key, value in data.items()}
        reference = r"\[%key:component::nec_cinema::(.+)%\]"
        if isinstance(data, str) and (ref := re.fullmatch(reference, data)):
            found: Any = strings
            for part in ref.group(1).split("::"):
                found = found[part]
            return found
        return data

    strings = _load("strings.json")
    # Home Assistant reads translations/en.json for a custom integration, so it
    # holds the texts the references in strings.json point to.
    assert _load("translations/en.json") == resolve(strings)
    assert keys(_load("translations/nl.json")) == keys(strings)


_REFERENCE = re.compile(r"\[%key:component::nec_cinema::(.+)%\]")


def _duplicate_flow_texts(strings: dict[str, Any]) -> list[str]:
    """Flow texts that appear twice, the way hassfest looks for them.

    Within the config and options flows, a step description, a data field, a
    data_description field, or an abort or error message that repeats an
    earlier text of the same kind is a duplicate. The earlier one is the
    original: config before options, the "user" step before other steps, then
    alphabetical. A text that is already a reference does not count.
    """
    copies: dict[tuple[str, str], list[tuple[str, ...]]] = {}
    for flow in ("config", "options"):
        flow_strings = strings.get(flow, {})
        for step_id, step in flow_strings.get("step", {}).items():
            places = [
                ("description", (flow, "step", step_id, "description"), step.get("description"))
            ]
            for kind in ("data", "data_description"):
                places += [
                    (kind, (flow, "step", step_id, kind, field), text)
                    for field, text in step.get(kind, {}).items()
                ]
            for kind, path, text in places:
                if text and not _REFERENCE.fullmatch(text):
                    copies.setdefault((kind, text), []).append(path)
        for kind in ("abort", "error"):
            for key, text in flow_strings.get(kind, {}).items():
                if not _REFERENCE.fullmatch(text):
                    copies.setdefault(("message", text), []).append((flow, kind, key))

    found = []
    for paths in copies.values():
        source, *duplicates = sorted(
            paths, key=lambda path: (path[0] != "config", path[2] != "user", path)
        )
        found += [f"{'.'.join(path)} duplicates {'.'.join(source)}" for path in duplicates]
    return found


def test_no_duplicate_flow_texts() -> None:
    """No config or options flow text is written out twice; repeats are references.

    Hassfest warns about such duplicates, and the hassfest workflow fails on
    warnings. A reference points only one level deep, to a written-out text.
    """
    strings = _load("strings.json")
    assert _duplicate_flow_texts(strings) == []

    def texts(data: dict[str, Any]) -> list[str]:
        found = []
        for value in data.values():
            found += texts(value) if isinstance(value, dict) else [value]
        return found

    for text in texts(strings):
        if ref := _REFERENCE.fullmatch(text):
            target: Any = strings
            for part in ref.group(1).split("::"):
                target = target[part]
            assert not _REFERENCE.fullmatch(target), text


_HOST_REFERENCE = "[%key:component::nec_cinema::config::step::user::data::host%]"


def test_duplicate_flow_texts_are_found() -> None:
    """The duplicate check itself catches a repeated text, and names the original."""
    strings = {
        "config": {
            "step": {
                "user": {"data": {"host": "Host"}},
                "reconfigure": {"data": {"host": "Host"}},
            },
            "abort": {"already_configured": "Already set up"},
        },
        "options": {
            "step": {"init": {"data": {"host": _HOST_REFERENCE}}},
            "error": {"cannot_connect": "Already set up"},
        },
    }
    assert _duplicate_flow_texts(strings) == [
        "config.step.reconfigure.data.host duplicates config.step.user.data.host",
        "options.error.cannot_connect duplicates config.abort.already_configured",
    ]
