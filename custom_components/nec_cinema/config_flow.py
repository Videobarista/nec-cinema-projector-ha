"""Config flow for the Sharp NEC cinema projector."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from typing import Any, NamedTuple

import voluptuous as vol

from homeassistant.components import network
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
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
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
from .search import async_find_nec_devices

_LOGGER = logging.getLogger(__name__)

# Longest the search for projectors may keep the form waiting, and longest one
# device gets to answer. A head that is busy warming up takes some seconds; one
# that does not make it can still be added by its address.
SEARCH_TIMEOUT = 20.0
SEARCH_PROBE_TIMEOUT = 8.0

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


class FoundProjector(NamedTuple):
    """A projector the search found on Home Assistant's own network."""

    model: str
    mac: str


def _user_schema(found: dict[str, FoundProjector]) -> vol.Schema:
    """Return the form for adding a projector.

    Without anything found the address is a plain text field. Otherwise it is a
    list of what was found, in which another address can still be typed.
    """
    host_field: Any = str
    if found:
        host_field = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=host, label=f"{projector.model} - {host}")
                    for host, projector in found.items()
                ],
                custom_value=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
    return vol.Schema(
        {
            vol.Required(CONF_HOST): host_field,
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


def _reconfigure_schema() -> vol.Schema:
    """Return the form for moving a projector to another address."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(CONF_PROJECTOR_ID): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
        }
    )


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
        # What the search found, by IP address.
        self._found: dict[str, FoundProjector] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick a projector found on the network, or type its address."""
        errors: dict[str, str] = {}
        if user_input is None:
            self._found = await self._async_search()
        else:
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
                    if (found := self._found.get(host)) is not None:
                        # Lets Home Assistant recognise it from now on.
                        user_input[CONF_MAC] = found.mac
                    return self.async_create_entry(title=title, data=user_input)

        # Keep what was typed when the form comes back with an error; until
        # then the first projector found is filled in.
        suggested = user_input
        if suggested is None and self._found:
            suggested = {CONF_HOST: next(iter(self._found))}
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(_user_schema(self._found), suggested),
            errors=errors,
            description_placeholders={"found": str(len(self._found))},
        )

    async def _async_search(self) -> dict[str, FoundProjector]:
        """Search Home Assistant's own network for projectors, without ever failing.

        The search is a convenience: whatever goes wrong with it, the form has
        to come up so that the projector can be added by its address.
        """
        try:
            async with asyncio.timeout(SEARCH_TIMEOUT):
                return await self._async_find_projectors()
        except TimeoutError:
            _LOGGER.debug("the search for projectors took too long, going on without it")
        except Exception:
            _LOGGER.warning(
                "The search for projectors failed; a projector can still be added by its address",
                exc_info=True,
            )
        return {}

    async def _async_find_projectors(self) -> dict[str, FoundProjector]:
        """Return the projectors on the network that are not set up yet, by IP address."""
        interfaces = [
            f"{address['address']}/{address['network_prefix']}"
            for adapter in await network.async_get_adapters(self.hass)
            if adapter["enabled"]
            for address in adapter["ipv4"]
        ]
        # Projectors that are set up are left out before anything is sent to
        # them: some heads accept only one control connection at a time.
        entries = self._async_current_entries(include_ignore=False)
        known = {entry.data.get(CONF_HOST) for entry in entries}
        known |= {entry.data.get(CONF_MAC) for entry in entries}
        serials = {entry.unique_id for entry in entries}
        candidates = {
            host: mac
            for host, mac in (await async_find_nec_devices(interfaces)).items()
            if host not in known and mac not in known
        }

        async def _async_identify(host: str, mac: str) -> FoundProjector | None:
            """Return the projector at this address, or None if it is not a new one."""
            try:
                async with asyncio.timeout(SEARCH_PROBE_TIMEOUT):
                    model, serial = await _probe(host, DEFAULT_PORT, 0)
            except (NecError, TimeoutError) as err:
                _LOGGER.debug("NEC device that does not answer as a projector: %r", err)
                return None
            except Exception:
                _LOGGER.exception("unexpected error while contacting a device that was found")
                return None
            if serial is not None and serial in serials:
                return None
            return FoundProjector(model or DEFAULT_NAME, mac)

        projectors = await asyncio.gather(
            *(_async_identify(host, mac) for host, mac in candidates.items())
        )
        return {
            host: projector
            for host, projector in zip(candidates, projectors, strict=True)
            if projector is not None
        }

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

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address, port or projector ID of a projector that is set up.

        The new address is only saved once the head there answers with the
        serial number of this projector, so the entities, their history and
        the automations that use them all stay. A projector that reports no
        serial number cannot be checked that way and has to be added again.
        """
        entry = self._get_reconfigure_entry()
        by_address = entry.unique_id == (
            f"{entry.data[CONF_HOST]}:{entry.data.get(CONF_PORT, DEFAULT_PORT)}"
        )
        if by_address:
            return self.async_abort(reason="no_serial")

        errors: dict[str, str] = {}
        if user_input is not None:
            host = clean_host(user_input[CONF_HOST])
            if host is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                try:
                    _model, serial = await _probe(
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
                    if serial != entry.unique_id:
                        return self.async_abort(reason="wrong_projector")
                    # The update listener reloads the entry with the new address.
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            CONF_HOST: host,
                            CONF_PORT: user_input[CONF_PORT],
                            CONF_PROJECTOR_ID: user_input[CONF_PROJECTOR_ID],
                        },
                    )
                    return self.async_abort(reason="reconfigure_successful")

        suggested = user_input or {
            CONF_HOST: entry.data[CONF_HOST],
            CONF_PORT: entry.data.get(CONF_PORT, DEFAULT_PORT),
            CONF_PROJECTOR_ID: entry.data.get(CONF_PROJECTOR_ID, 0),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(_reconfigure_schema(), suggested),
            errors=errors,
            description_placeholders={"name": entry.title},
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
