"""Sensor entities for the NEC cinema projector."""

from __future__ import annotations

import re

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import COMMAND_OUTCOMES, PROCESS_STATUS, PROCESS_STATUS_UNKNOWN
from .coordinator import NecCinemaConfigEntry, NecCinemaCoordinator
from .entity import NecCinemaEntity

# The coordinator polls; commands share one connection and the client sends
# one request at a time, so Home Assistant need not limit them itself.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NecCinemaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        NecProcessStatus(coordinator),
        NecLightHours(coordinator),
        NecCoolingRemaining(coordinator),
        NecCoolingProgress(coordinator),
        NecCurrentTitle(coordinator),
        NecErrors(coordinator),
        NecLastSeen(coordinator),
        NecLastCommand(coordinator),
    ]
    if coordinator.light_hours_detailed:
        entities.append(NecLampStrikes(coordinator))
    if coordinator.lamp_details:
        entities.extend([NecLampRemaining(coordinator), NecLampLockout(coordinator)])
    if coordinator.has_lamp2:
        entities.extend(
            [
                NecLamp2Hours(coordinator),
                NecLamp2Remaining(coordinator),
                NecLamp2Strikes(coordinator),
            ]
        )
    if coordinator.lamp_output_kind == "percent":
        entities.append(NecLightPower(coordinator))
    elif coordinator.lamp_output_kind == "watt":
        entities.extend(
            [
                NecLampWatt(coordinator),
                NecLampAmpere(coordinator),
                NecLampVolt(coordinator),
            ]
        )
    entities.extend(
        NecTemperature(coordinator, index, name)
        for index, name in enumerate(coordinator.thermal_names)
    )
    async_add_entities(entities)


class NecProcessStatus(NecCinemaEntity, SensorEntity):
    """The projector process status."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [*PROCESS_STATUS.values(), PROCESS_STATUS_UNKNOWN]

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "process_status")

    @property
    def native_value(self) -> str:
        """Return the current process status."""
        return self.coordinator.data.process_status


class NecLightHours(NecCinemaEntity, SensorEntity):
    """Lamp or light source usage time."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "light_hours")
        if coordinator.has_lamp2:
            # Named after lamp 1 so it sorts next to its lamp 2 counterpart.
            self._attr_translation_key = "lamp1_hours"

    @property
    def native_value(self) -> float | None:
        """Return the usage time in hours."""
        return self.coordinator.data.light_hours

    @property
    def extra_state_attributes(self) -> dict[str, int | None]:
        """Return the hour count at which the projector starts warning."""
        return {"warning_hours": self.coordinator.data.light_warning_hours}


class NecLampRemaining(NecCinemaEntity, SensorEntity):
    """Remaining lamp life as the projector calculates it."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp_remaining")
        if coordinator.has_lamp2:
            # Named after lamp 1 so it sorts next to its lamp 2 counterpart.
            self._attr_translation_key = "lamp1_remaining"

    @property
    def native_value(self) -> int | None:
        """Return the remaining life in percent."""
        return self.coordinator.data.light_remaining


class NecLampStrikes(NecCinemaEntity, SensorEntity):
    """How often the lamp has been struck."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp_strikes")
        if coordinator.has_lamp2:
            # Named after lamp 1 so it sorts next to its lamp 2 counterpart.
            self._attr_translation_key = "lamp1_strikes"

    @property
    def native_value(self) -> int | None:
        """Return the strike count."""
        return self.coordinator.data.light_strikes


class NecLamp2Hours(NecCinemaEntity, SensorEntity):
    """Usage time of the second lamp."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp2_hours")

    @property
    def native_value(self) -> int | None:
        """Return the usage time of lamp 2."""
        return self.coordinator.data.lamp2_hours

    @property
    def extra_state_attributes(self) -> dict[str, int | None]:
        """Return the strike count of lamp 2."""
        return {"strikes": self.coordinator.data.lamp2_strikes}


class NecLamp2Remaining(NecCinemaEntity, SensorEntity):
    """Remaining life of the second lamp."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp2_remaining")

    @property
    def native_value(self) -> int | None:
        """Return the remaining life of lamp 2 in percent."""
        return self.coordinator.data.lamp2_remaining


class NecLamp2Strikes(NecCinemaEntity, SensorEntity):
    """How often the second lamp has been struck."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp2_strikes")

    @property
    def native_value(self) -> int | None:
        """Return the strike count of lamp 2."""
        return self.coordinator.data.lamp2_strikes


class NecLightPower(NecCinemaEntity, SensorEntity):
    """Light source power setting."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "light_power")

    @property
    def native_value(self) -> float | None:
        """Return the configured light output."""
        return self.coordinator.data.light_power


class NecLampWatt(NecCinemaEntity, SensorEntity):
    """Measured lamp power, reported by the lamp power supply."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp_watt")

    @property
    def native_value(self) -> float | None:
        """Return the measured lamp power."""
        return self.coordinator.data.lamp_watt


class NecLampAmpere(NecCinemaEntity, SensorEntity):
    """Measured lamp current."""

    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp_ampere")

    @property
    def native_value(self) -> float | None:
        """Return the measured lamp current."""
        return self.coordinator.data.lamp_ampere


class NecLampVolt(NecCinemaEntity, SensorEntity):
    """Measured lamp voltage, which climbs as a xenon bulb ages."""

    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp_volt")

    @property
    def native_value(self) -> float | None:
        """Return the measured lamp voltage."""
        return self.coordinator.data.lamp_volt


class NecLampLockout(NecCinemaEntity, SensorEntity):
    """Seconds before the lamp may be switched again, on dual lamp heads.

    For about 90 seconds after striking the lamp cannot be put out, and for
    about as long after putting it out it cannot be struck again or moved to
    another lamp mode. Commands sent meanwhile are refused by the projector.
    """

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "lamp_lockout")

    @property
    def native_value(self) -> int | None:
        """Return the seconds left of the switching lockout."""
        return self.coordinator.data.lockout_remaining


class NecCoolingRemaining(NecCinemaEntity, SensorEntity):
    """Remaining cooling time, zero outside the cooling phase."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "cooling_remaining")

    @property
    def native_value(self) -> int | None:
        """Return the seconds of cooling left."""
        return self.coordinator.data.cooling_remaining


class NecCoolingProgress(NecCinemaEntity, SensorEntity):
    """Cooling time left as a percentage, for bar and gauge cards.

    Runs from 100 down to 0 during cooling, and reads 0 otherwise. A gauge set
    up on the cooling time in seconds would need its maximum set to however long
    this projector takes to cool; this one does not.
    """

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "cooling_progress")

    @property
    def native_value(self) -> int | None:
        """Return the share of the cooling time still to go."""
        return self.coordinator.data.cooling_progress


class NecCurrentTitle(NecCinemaEntity, SensorEntity):
    """The title currently selected on the projector."""

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "current_title")

    @property
    def native_value(self) -> str | None:
        """Return the title name."""
        return self.coordinator.data.title_name or None

    @property
    def extra_state_attributes(self) -> dict[str, int | None]:
        """Return the title and preset numbers."""
        return {
            "title_number": self.coordinator.data.title_number,
            "preset_number": self.coordinator.data.preset_number,
        }


class NecErrors(NecCinemaEntity, SensorEntity):
    """Number of errors the projector reports."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "errors")

    @property
    def native_value(self) -> int:
        """Return how many errors are active."""
        return len(self.coordinator.data.errors)

    @property
    def extra_state_attributes(self) -> dict[str, list[str]]:
        """Return the error messages."""
        return {"messages": self.coordinator.data.errors}


class NecLastSeen(NecCinemaEntity, SensorEntity):
    """When the projector last answered."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "last_seen")

    @property
    def available(self) -> bool:
        """Remain available while the projector is unreachable."""
        return True

    @property
    def native_value(self):
        """Return the last successful poll."""
        return self.coordinator.data.last_seen


class NecTemperature(NecCinemaEntity, SensorEntity):
    """One of the projector's thermal sensors."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: NecCinemaCoordinator, index: int, name: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, f"temperature_{index}")
        self._sensor_name = name
        # "Temperature DMD-B", "Temperature 2": grouped instead of scattered.
        numbered = re.fullmatch(r"Temp(?:erature)?\s*(\d+)", name)
        self._attr_translation_key = "temperature"
        self._attr_translation_placeholders = {
            "sensor": numbered.group(1) if numbered else name
        }

    @property
    def native_value(self) -> float | None:
        """Return the measured temperature."""
        return self.coordinator.data.temperatures.get(self._sensor_name)


class NecLastCommand(NecCinemaEntity, SensorEntity):
    """How the most recent command to the projector went.

    Put on a dashboard, this saves digging through the log after a command is
    refused: the wording the projector used, the status it was in and the raw
    NAK code are all attributes.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(COMMAND_OUTCOMES)
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NecCinemaCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "last_command")

    @property
    def available(self) -> bool:
        """Remain available while the projector is unreachable."""
        return True

    @property
    def native_value(self) -> str | None:
        """Return the outcome of the last command."""
        last = self.coordinator.last_command
        return last["outcome"] if last else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Return the detail behind that outcome."""
        last = self.coordinator.last_command or {}
        return {
            "message": last.get("message"),
            "action": last.get("action"),
            "code": last.get("code"),
            "projector_status": last.get("projector_status"),
            "at": last.get("at"),
            "pending": self.coordinator.pending_actions,
        }
