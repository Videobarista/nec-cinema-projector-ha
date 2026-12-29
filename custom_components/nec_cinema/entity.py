"""Shared entity base for the NEC cinema projector."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any

from homeassistant.const import CONF_HOST
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import NecConnectionError, NecError, NecLampLockoutError, NecLockedError, NecNakError
from .const import DOMAIN, TRANSIENT_NAK_CODES
from .coordinator import NecCinemaCoordinator

_LOGGER = logging.getLogger(__name__)


def command_error(err: NecError, name: str) -> HomeAssistantError | None:
    """Return the error to raise for a command that was not carried out, if any.

    None means the projector put the command off because of what it is doing:
    starting up, cooling, or the lamp switching lockout of a dual lamp head.
    That is normal cinema operation and clears by itself, so it is not raised.
    Everything else needs someone to look at it.
    """
    if isinstance(err, NecLampLockoutError):
        return None
    if isinstance(err, NecLockedError):
        key, placeholders = "control_locked", {"name": name}
    elif isinstance(err, NecNakError):
        if err.code in TRANSIENT_NAK_CODES:
            return None
        key, placeholders = "command_refused", {"name": name, "reason": str(err)}
    elif isinstance(err, NecConnectionError):
        key, placeholders = "not_reachable", {"name": name}
    else:
        key, placeholders = "command_failed", {"name": name, "reason": str(err)}
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


class NecCinemaEntity(CoordinatorEntity[NecCinemaCoordinator]):
    """Base entity tied to one projector."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: NecCinemaCoordinator, key: str) -> None:
        """Initialise the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_identifier}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.device_identifier)},
            manufacturer="Sharp NEC Display Solutions",
            model=coordinator.model,
            name=coordinator.entry.title,
            serial_number=coordinator.serial,
            configuration_url=f"http://{coordinator.entry.data[CONF_HOST]}/",
        )

    @property
    def available(self) -> bool:
        """Entities other than the media player follow the projector's reachability."""
        return super().available and self.coordinator.data.available

    async def async_run_command(self, action: str, *args: Any) -> None:
        """Send a projector command; see async_guarded for what is raised."""
        await self.async_guarded(self.coordinator.async_send, action, *args)

    async def async_guarded(self, call: Callable[..., Awaitable[None]], *args: Any) -> None:
        """Run a coordinator call and raise a translated error for real failures.

        Every outcome is kept in the Last command sensor, with the projector's
        own reason. A projector that cannot be reached, refuses the command
        outright or has manual control locked is raised as an error. A command
        put off because the projector is starting up, cooling or in its lamp
        switching lockout is not: that is normal cinema operation, nobody can
        fix it, and raising would log an error for every such press. Those
        are only logged at debug level; automations can check the Status and
        Lamp switching lockout sensors first.
        """
        try:
            await call(*args)
        except NecError as err:
            self.coordinator.async_update_listeners()
            error = command_error(err, self.coordinator.entry.title)
            if error is None:
                _LOGGER.debug("%s: command put off by the projector: %s", self.entity_id, err)
                return
            raise error from err
