"""The Sharp NEC cinema projector integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.const import CONF_MAC, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    service,
)
from homeassistant.helpers.typing import ConfigType

from .client import NecError
from .const import DOMAIN, LENS_AXES
from .coordinator import NecCinemaConfigEntry, NecCinemaCoordinator
from .mac_address import lookup_mac_address

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.COVER,
    Platform.MEDIA_PLAYER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SELECT_TITLE = "select_title"
SERVICE_SELECT_MACRO = "select_macro"
SERVICE_LENS_CONTROL = "lens_control"
SERVICE_PICTURE_MUTE = "picture_mute"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, which act on the projector's media player."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SELECT_TITLE,
        entity_domain=MEDIA_PLAYER_DOMAIN,
        schema={vol.Required("title"): vol.All(vol.Coerce(int), vol.Range(min=0, max=99))},
        func="async_select_title",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SELECT_MACRO,
        entity_domain=MEDIA_PLAYER_DOMAIN,
        schema={vol.Required("macro"): vol.All(vol.Coerce(int), vol.Range(min=1, max=20))},
        func="async_select_macro",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_LENS_CONTROL,
        entity_domain=MEDIA_PLAYER_DOMAIN,
        schema={
            vol.Required("axis"): vol.In(list(LENS_AXES)),
            vol.Required("direction"): vol.In(["plus", "minus"]),
            vol.Optional("duration", default=0.25): vol.All(
                vol.Coerce(float), vol.In([0.25, 0.5, 1.0])
            ),
        },
        func="async_lens_control",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_PICTURE_MUTE,
        entity_domain=MEDIA_PLAYER_DOMAIN,
        schema={vol.Required("enabled"): cv.boolean},
        func="async_picture_mute",
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: NecCinemaConfigEntry) -> bool:
    """Set up a projector from a config entry.

    A projector that does not answer is set up from what it reported last
    time and shows as off until it does. Only one that has never answered
    keeps the entry waiting.
    """
    coordinator = NecCinemaCoordinator(hass, entry)
    try:
        await coordinator.async_probe()
    except NecError as err:
        await coordinator.client.close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="never_reached",
            translation_placeholders={"name": entry.title, "reason": str(err)},
        ) from err

    await coordinator.async_config_entry_first_refresh()
    _remove_unsupported_lamp_sensors(hass, coordinator)
    _remove_retired_entities(hass, coordinator)

    entry.runtime_data = coordinator
    coordinator.settings = _settings(entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_update_listener))
    async_link_mac_address(hass, entry)
    _async_learn_mac_address(hass, entry)

    async def _async_close_on_stop(_event: Event) -> None:
        """Stop polling and close the connection when Home Assistant stops.

        Home Assistant does not unload config entries when it stops, so
        without this the socket would only go away with the process. A
        command sent while stopping, by an automation for instance, still
        works: it opens a new connection.
        """
        await coordinator.async_shutdown()
        await coordinator.client.close()

    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _async_close_on_stop))
    return True


def _remove_unsupported_lamp_sensors(
    hass: HomeAssistant, coordinator: NecCinemaCoordinator
) -> None:
    """Drop lamp output sensors this head cannot feed.

    Which lamp output command a head answers is decided at setup, so entities
    left behind by an earlier version would otherwise sit in the UI forever
    showing "unavailable".
    """
    keep = {
        "percent": {"light_power"},
        "watt": {"lamp_watt", "lamp_ampere", "lamp_volt"},
    }.get(coordinator.lamp_output_kind or "", set())
    stale = {"light_power", "lamp_watt", "lamp_ampere", "lamp_volt"} - keep

    registry = er.async_get(hass)
    for key in stale:
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{coordinator.device_identifier}_{key}"
        )
        if entity_id:
            _LOGGER.debug("removing unsupported entity %s", entity_id)
            registry.async_remove(entity_id)


def _remove_retired_entities(hass: HomeAssistant, coordinator: NecCinemaCoordinator) -> None:
    """Drop entities that earlier versions created and this one no longer does.

    The Light control mode select was replaced in 1.11 by the Light source
    switch, for now, and the Start dark switch, for the next power-up.
    """
    registry = er.async_get(hass)
    for platform, key in (("select", "light_mode"),):
        entity_id = registry.async_get_entity_id(
            platform, DOMAIN, f"{coordinator.device_identifier}_{key}"
        )
        if entity_id:
            _LOGGER.debug("removing retired entity %s", entity_id)
            registry.async_remove(entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: NecCinemaConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.client.close()
    return unloaded


def _settings(entry: NecCinemaConfigEntry) -> dict[str, Any]:
    """Return what the entry runs with; a MAC address learned later is not part of it.

    The title is included, as the device takes its name from it.
    """
    data = {key: value for key, value in entry.data.items() if key != CONF_MAC}
    return {"title": entry.title, "data": data, "options": dict(entry.options)}


async def async_update_listener(hass: HomeAssistant, entry: NecCinemaConfigEntry) -> None:
    """Reload the entry when its settings change.

    A MAC address found on the network changes no setting, so it is only added
    to the device page, without a reload.
    """
    if _settings(entry) != entry.runtime_data.settings:
        await hass.config_entries.async_reload(entry.entry_id)
        return
    async_link_mac_address(hass, entry)


@callback
def async_link_mac_address(hass: HomeAssistant, entry: NecCinemaConfigEntry) -> None:
    """Show the projector's MAC address on its device page, once it is known.

    It also lets Home Assistant's network discovery recognise the projector
    when it gets a new IP address. A MAC address that another integration (a
    router, for instance) already registered on a device of its own cannot be
    added; the device then shows no MAC address and nothing else changes.
    """
    mac = entry.data.get(CONF_MAC)
    if not mac:
        return
    identifier = (DOMAIN, entry.runtime_data.device_identifier)
    registry = dr.async_get(hass)
    device = next(
        (
            device
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
            if identifier in device.identifiers
        ),
        None,
    )
    connection = (dr.CONNECTION_NETWORK_MAC, mac)
    if device is None or connection in device.connections:
        return
    try:
        registry.async_update_device(
            device.id, new_connections=set(device.connections) | {connection}
        )
    except dr.DeviceConnectionCollisionError:
        # The error names the other device and the address; neither belongs in
        # a log that may end up in a public issue.
        _LOGGER.info(
            "The MAC address of %s is already registered to another device in Home "
            "Assistant, so it is not shown on the projector's device page",
            entry.title,
        )


@callback
def _async_learn_mac_address(hass: HomeAssistant, entry: NecCinemaConfigEntry) -> None:
    """Look the MAC address up in the ARP cache once the projector has answered.

    One lookup per start, and only while no MAC address is known. The address is
    stored in the entry, which the update listener adds to the device page.
    """
    if entry.data.get(CONF_MAC):
        return
    coordinator = entry.runtime_data
    started = False

    async def _async_lookup(address: str) -> None:
        mac = await hass.async_add_executor_job(lookup_mac_address, address)
        if mac is None:
            _LOGGER.debug("No MAC address for %s in the ARP cache", entry.title)
            return
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MAC: mac})

    @callback
    def _async_check() -> None:
        nonlocal started
        address = coordinator.client.peer_address
        if started or address is None or not coordinator.data or not coordinator.data.available:
            return
        started = True
        entry.async_create_background_task(hass, _async_lookup(address), f"{DOMAIN} MAC lookup")

    entry.async_on_unload(coordinator.async_add_listener(_async_check))
    _async_check()
