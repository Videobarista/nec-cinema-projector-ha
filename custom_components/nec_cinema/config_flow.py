"""Config flow for the Sharp NEC cinema projector."""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .client import NecClient, NecConnectionError, NecError, NecNakError, NecProjector
from .const import (
    CONF_MACROS,
    CONF_PROJECTOR_ID,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)
from .coordinator import resolve_model

_LOGGER = logging.getLogger(__name__)

# Longest text accepted for the hand written preset names in the options.
MAX_MACROS_LENGTH = 2000

# A host name: labels of letters, digits, hyphens and underscores, separated
# by dots. Anything else, such as a scheme, a path or a port, is not one.
_HOSTNAME = re.compile(
    r"(?!-)[A-Za-z0-9_-]{1,63}(?<!-)(?:\.(?!-)[A-Za-z0-9_-]{1,63}(?<!-))*\.?"
)


def clean_host(value: str) -> str | None:
    """Return the address to connect to, or None when the text is not one.

    The field is free text, so it is checked before anything is sent to it:
    surrounding spaces and the brackets of an IPv6 address are dropped, and a
    URL, a path or an address with a port is turned down with a clear message
    instead of a connection error.
    """
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not _HOSTNAME.fullmatch(host):
            return None
    return host


USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
        vol.Optional(CONF_PROJECTOR_ID, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=255)
        ),
    }
)


async def _probe(host: str, port: int, projector_id: int) -> tuple[str | None, str | None]:
    """Return the model name and serial number of the projector."""
    client = NecClient(host, port, projector_id)
    projector = NecProjector(client)
    try:
        reported = await projector.model_name()
        try:
            serial = await projector.serial_number()
        except NecConnectionError:
            raise
        except NecError:
            serial = None
        try:
            projector_type, subtype = await projector.projector_info()
        except NecConnectionError:
            raise
        except NecError:
            projector_type, subtype = None, None
        return resolve_model(projector_type, subtype, reported), serial
    finally:
        await client.close()


def _is_ip_address(host: str) -> bool:
    """Whether ``host`` is an IP address rather than a host name."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class NecCinemaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the user flow and projectors found on the network."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialise the flow."""
        self._discovered: dict[str, Any] = {}
        self._discovered_model = DEFAULT_NAME

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the address of the projector."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = clean_host(user_input[CONF_HOST])
            if host is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                user_input = {**user_input, CONF_HOST: host}
                self._async_abort_entries_match({CONF_HOST: host})
                try:
                    model, serial = await _probe(
                        host, user_input[CONF_PORT], user_input[CONF_PROJECTOR_ID]
                    )
                except NecNakError:
                    errors["base"] = "refused"
                except NecError:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("unexpected error while contacting the projector")
                    errors["base"] = "unknown"
                else:
                    # Not raise_on_progress: a projector that was also found on
                    # the network can still be added by hand; adding it ends
                    # the discovery.
                    await self.async_set_unique_id(
                        serial or f"{host}:{user_input[CONF_PORT]}", raise_on_progress=False
                    )
                    self._abort_if_unique_id_configured()
                    title = user_input[CONF_NAME]
                    if title == DEFAULT_NAME and model:
                        title = model
                    return self.async_create_entry(title=title, data=user_input)

        # Keep what was typed when the form comes back with an error.
        schema = self.add_suggested_values_to_schema(USER_SCHEMA, user_input)
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """Handle a device Home Assistant saw on the network.

        It is either a projector that is set up already (Home Assistant matched
        its MAC address) or a device with the MAC address prefix of the heads.
        NEC Platforms uses that prefix for other products too, so a new device
        is only offered when it answers the cinema control protocol.
        """
        host = discovery_info.ip
        mac = dr.format_mac(discovery_info.macaddress)
        entries = self._async_current_entries(include_ignore=False)

        # A projector set up before, recognised by its MAC address.
        for entry in entries:
            if entry.data.get(CONF_MAC) == mac:
                await self._async_follow_address(entry, host)
                return self.async_abort(reason="already_configured")
        # A projector set up by address that did not know its MAC address yet.
        for entry in entries:
            if entry.data.get(CONF_HOST) == host:
                self._async_learn_mac(entry, mac)
                return self.async_abort(reason="already_configured")

        port = DEFAULT_PORT
        try:
            model, serial = await _probe(host, port, 0)
        except NecError:
            return self.async_abort(reason="not_nec_projector")
        except Exception:
            _LOGGER.exception("unexpected error while contacting a discovered device")
            return self.async_abort(reason="not_nec_projector")

        await self.async_set_unique_id(serial or f"{host}:{port}")
        # A projector set up under a host name, or at an address it no longer
        # has: the serial number proves it is the same head.
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, self.unique_id)
        if entry is not None and entry.source != SOURCE_IGNORE:
            self._async_learn_mac(entry, mac)
            await self._async_follow_address(entry, host, verified=True)
        self._abort_if_unique_id_configured()

        self._discovered = {
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_NAME: DEFAULT_NAME,
            CONF_PROJECTOR_ID: 0,
            CONF_MAC: mac,
        }
        self._discovered_model = model or DEFAULT_NAME
        self.context["title_placeholders"] = {"name": self._discovered_model}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user confirm a projector found on the network."""
        if user_input is not None:
            return self.async_create_entry(title=self._discovered_model, data=self._discovered)
        self._set_confirm_only()
        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders={
                "model": self._discovered_model,
                "host": self._discovered[CONF_HOST],
            },
        )

    @callback
    def _async_learn_mac(self, entry: ConfigEntry, mac: str) -> None:
        """Store the MAC address of a projector that did not know it yet."""
        if entry.data.get(CONF_MAC) != mac:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MAC: mac})

    async def _async_follow_address(
        self, entry: ConfigEntry, host: str, *, verified: bool = False
    ) -> None:
        """Move a projector to the new IP address it got from DHCP.

        Only an entry set up by IP address follows; a host name entered by the
        user is never replaced. Unless ``verified``, the new address first has
        to answer with the serial number of this projector.
        """
        current = entry.data.get(CONF_HOST)
        if current == host or not current or not _is_ip_address(current):
            return
        if not verified:
            port = int(entry.data.get(CONF_PORT, DEFAULT_PORT))
            try:
                _model, serial = await _probe(host, port, entry.data.get(CONF_PROJECTOR_ID, 0))
            except NecError:
                return
            if serial is None or serial != entry.unique_id:
                return
        _LOGGER.info("%s moved to a new IP address, following it", entry.title)
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: host})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> NecCinemaOptionsFlow:
        """Return the options flow."""
        return NecCinemaOptionsFlow()


class NecCinemaOptionsFlow(OptionsFlow):
    """Handle the options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage polling interval and macro names."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(
                    "scan_interval",
                    default=options.get("scan_interval", DEFAULT_SCAN_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=300)),
                vol.Optional(CONF_MACROS, default=options.get(CONF_MACROS, "")): vol.All(
                    str, vol.Length(max=MAX_MACROS_LENGTH)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
