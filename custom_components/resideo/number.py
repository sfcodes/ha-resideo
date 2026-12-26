"""Number platform for the Resideo integration — writable numeric device settings.

- **Freeze Protection** low-temperature floor (``freezeProtection`` → ``/configuration``
  ``Reported.FreezeProtection.LowLimitDegrees``).
- **Setpoint Limits** — per-mode heat/cool floor & ceiling (``setPointCapabilities`` →
  ``/configuration`` ``Reported.{Maximum,Minimum}{Heat,Cool}SetpointAllowed``).

Writes are **optimistic + reconciled**, mirroring the climate/switch entities.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .aioresideo import Resideo, ResideoConfiguration
from .aioresideo.exceptions import ResideoError
from .coordinator import (
    ResideoConfigEntry,
    ResideoDataUpdateCoordinator,
    ResideoDeviceData,
)
from .entity import (
    OptimisticWriteMixin,
    ResideoDisplaySettingEntity,
    ResideoEntity,
    backlight_is_writable,
)

# Writes are commands; serialize service calls per platform (reads are pure push).
PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class ResideoNumberEntityDescription(NumberEntityDescription):
    """A writable numeric device setting."""

    value_fn: Callable[[ResideoDeviceData], float | None]
    set_fn: Callable[[Resideo, str, float], Awaitable[Any]]
    exists_fn: Callable[[ResideoDeviceData], bool] = lambda _data: True
    # ``(min, max)`` as the device reports it, for a range that isn't the same on every device.
    range_fn: Callable[[ResideoDeviceData], tuple[float, float] | None] | None = None


DEVICE_NUMBERS: tuple[ResideoNumberEntityDescription, ...] = (
    # The cloud takes a humidity setpoint only in steps of 5 (``42`` -> 400). Shown when the
    # thermostat reports a setpoint and its range.
    ResideoNumberEntityDescription(
        key="humidifier_setpoint",
        translation_key="humidifier_setpoint",
        device_class=NumberDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        native_step=5,
        mode=NumberMode.SLIDER,
        value_fn=lambda d: d.thermostat.humidifier_setpoint,
        set_fn=lambda api, mac, v: api.async_set_humidifier_setpoint(mac, v),
        range_fn=lambda d: d.configuration.humidifier_setpoint_range,
        exists_fn=lambda d: (
            d.configuration.humidifier_setpoint_range is not None
            and d.thermostat.humidifier_setpoint is not None
        ),
    ),
    ResideoNumberEntityDescription(
        key="dehumidifier_setpoint",
        translation_key="dehumidifier_setpoint",
        device_class=NumberDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        native_step=5,
        mode=NumberMode.SLIDER,
        value_fn=lambda d: d.thermostat.dehumidifier_setpoint,
        set_fn=lambda api, mac, v: api.async_set_dehumidifier_setpoint(mac, v),
        range_fn=lambda d: d.configuration.dehumidifier_setpoint_range,
        exists_fn=lambda d: (
            d.configuration.dehumidifier_setpoint_range is not None
            and d.thermostat.dehumidifier_setpoint is not None
        ),
    ),
    ResideoNumberEntityDescription(
        key="freeze_protection_low_limit",
        translation_key="freeze_protection_low_limit",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        native_min_value=35,
        native_max_value=45,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.configuration.freeze_protection_low_limit,
        set_fn=lambda api, mac, v: api.async_set_freeze_protection(mac, v),
        exists_fn=lambda d: d.configuration.freeze_protection_configured,
    ),
)


@dataclass(frozen=True, kw_only=True)
class ResideoSetpointLimitNumberEntityDescription(NumberEntityDescription):
    """A Setpoint-Limit floor/ceiling.

    ``setPointCapabilities`` needs the **full four-field body** (a partial body 202s but is silently
    ignored), so these route through the coordinator's shared per-MAC overrides — the same full-body
    compose the accessory excludes use — instead of a direct per-field API call.

    The device also enforces ``minHeat <= minCool`` and ``maxHeat <= maxCool`` (the heat band stays at
    or below the cool band) and silently drops a violating write. Each control names its counterpart
    limit (``bound_field``) and whether that counterpart is this value's upper bound
    (``bound_is_upper`` — ``True`` => value must be ``<=`` counterpart; ``False`` => value ``>=``).
    """

    value_fn: Callable[[ResideoDeviceData], float | None]
    field: str  # coordinator kwarg: "heat_min" / "heat_max" / "cool_min" / "cool_max"
    bound_field: str  # the counterpart limit this value is constrained against
    bound_is_upper: bool
    exists_fn: Callable[[ResideoDeviceData], bool] = lambda _data: True


def _limit_desc(
    key: str,
    field: str,
    bound_field: str,
    bound_is_upper: bool,
    value_fn: Callable[[ResideoDeviceData], float | None],
) -> ResideoSetpointLimitNumberEntityDescription:
    return ResideoSetpointLimitNumberEntityDescription(
        key=key,
        translation_key=key,
        field=field,
        bound_field=bound_field,
        bound_is_upper=bound_is_upper,
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        native_min_value=50,
        native_max_value=90,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=value_fn,
        exists_fn=lambda d: value_fn(d) is not None,
    )


# Heat band must stay at/below the cool band: minHeat <= minCool, maxHeat <= maxCool.
SETPOINT_LIMIT_NUMBERS: tuple[ResideoSetpointLimitNumberEntityDescription, ...] = (
    _limit_desc("heat_setpoint_min", "heat_min", "cool_min", True, lambda d: d.configuration.min_heat_setpoint),
    _limit_desc("heat_setpoint_max", "heat_max", "cool_max", True, lambda d: d.configuration.max_heat_setpoint),
    _limit_desc("cool_setpoint_min", "cool_min", "heat_min", False, lambda d: d.configuration.min_cool_setpoint),
    _limit_desc("cool_setpoint_max", "cool_max", "heat_max", False, lambda d: d.configuration.max_cool_setpoint),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ResideoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Resideo numbers."""
    coordinator = entry.runtime_data
    entities: list[NumberEntity] = []
    for mac, data in coordinator.data.items():
        entities.extend(
            ResideoNumber(coordinator, mac, desc)
            for desc in DEVICE_NUMBERS
            if desc.exists_fn(data)
        )
        entities.extend(
            ResideoSetpointLimitNumber(coordinator, mac, desc)
            for desc in SETPOINT_LIMIT_NUMBERS
            if desc.exists_fn(data)
        )
        if backlight_is_writable(data.configuration):
            entities.extend(
                ResideoBrightnessNumber(coordinator, mac, key, field)
                for key, field in BRIGHTNESS_NUMBERS
                if {"Minimum", "Maximum"}
                <= set(data.configuration.backlight_capability.get(field) or {})
            )
    async_add_entities(entities)


# (key, key in Backlight and in BacklightCapability)
BRIGHTNESS_NUMBERS = (("active_brightness", "Active"), ("inactive_brightness", "Inactive"))


class ResideoBrightnessNumber(ResideoDisplaySettingEntity, NumberEntity):
    """The app's Active / Inactive Brightness Level.

    The app shows them in place of the offset while auto-brightness is off, so with it on
    these are unavailable (the thermostat keeps both levels meanwhile). In the app, dragging Active below
    Inactive took Inactive down with it; the same is done here, and an Inactive above Active
    is refused, since what the thermostat does with one was never seen.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self, coordinator: ResideoDataUpdateCoordinator, mac: str, key: str, field: str
    ) -> None:
        super().__init__(coordinator, mac, key, "backlight", field)
        self._attr_translation_key = key
        limits = coordinator.data[mac].configuration.backlight_capability[field]
        self._attr_native_min_value = limits["Minimum"]
        self._attr_native_max_value = limits["Maximum"]

    @property
    def available(self) -> bool:
        return super().available and not self._pending("AutoBacklightLevel")

    @property
    def native_value(self) -> float | None:
        return self._value

    async def async_set_native_value(self, value: float) -> None:
        level = int(value)
        if self._field == "Inactive":
            active = self._pending("Active")
            if level > active:
                raise ServiceValidationError(
                    f"Inactive brightness can't be above Active brightness ({active}). "
                    "Raise Active brightness first."
                )
            await self._async_write(level)
        elif self._pending("Inactive") > level:
            await self._async_write(level, Inactive=level)
        else:
            await self._async_write(level)


class ResideoNumber(OptimisticWriteMixin, ResideoEntity, NumberEntity):
    """A writable numeric device-setting (optimistic + reconciled; see ``OptimisticWriteMixin``)."""

    entity_description: ResideoNumberEntityDescription

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        description: ResideoNumberEntityDescription,
    ) -> None:
        super().__init__(coordinator, mac)
        self.entity_description = description
        self._attr_unique_id = f"{mac}_{description.key}"
        data = self._device_data
        if description.range_fn is not None and data is not None:
            limits = description.range_fn(data)
            if limits is not None:
                self._attr_native_min_value, self._attr_native_max_value = limits

    def _confirmed_values(self) -> dict[str, Any] | None:
        data = self._device_data
        if data is None:
            return None
        return {"native_value": self.entity_description.value_fn(data)}

    @property
    def native_value(self) -> float | None:
        if "native_value" in self._optimistic:
            return self._optimistic["native_value"]
        data = self._device_data
        return self.entity_description.value_fn(data) if data else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            await self.entity_description.set_fn(self.coordinator.api, self._mac, value)
        except ResideoError as err:
            raise HomeAssistantError(
                f"Failed to set {self.entity_description.key}: {err}"
            ) from err
        await self._async_post_write({"native_value": value})


class ResideoSetpointLimitNumber(OptimisticWriteMixin, ResideoEntity, NumberEntity):
    """A Setpoint-Limit floor/ceiling (optimistic + reconciled, ~2 s read-back).

    Writes go through the coordinator, which composes the full four-field ``setPointCapabilities``
    body from shared per-MAC overrides — so a second limit edit inside the read-back window can't
    clobber this one (the same race the accessory excludes guard against).
    """

    entity_description: ResideoSetpointLimitNumberEntityDescription

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        description: ResideoSetpointLimitNumberEntityDescription,
    ) -> None:
        super().__init__(coordinator, mac)
        self.entity_description = description
        self._attr_unique_id = f"{mac}_{description.key}"

    def _confirmed_values(self) -> dict[str, Any] | None:
        data = self._device_data
        if data is None:
            return None
        return {"native_value": self.entity_description.value_fn(data)}

    @callback
    def _on_optimistic_cleared(self, key: str) -> None:
        # Also release this limit's shared full-body override (see the coordinator helper).
        self.coordinator.setpoint_limit_override(self._mac).pop(
            self.entity_description.field, None
        )

    @property
    def native_value(self) -> float | None:
        if "native_value" in self._optimistic:
            return self._optimistic["native_value"]
        data = self._device_data
        return self.entity_description.value_fn(data) if data else None

    def _effective_limit(self, configuration: ResideoConfiguration, field: str) -> float | None:
        """The counterpart limit's pending (override) value, else its current config value.

        Override-aware so a just-issued, not-yet-confirmed edit to the counterpart is honored.
        """
        band = {
            "heat_min": configuration.min_heat_setpoint,
            "heat_max": configuration.max_heat_setpoint,
            "cool_min": configuration.min_cool_setpoint,
            "cool_max": configuration.max_cool_setpoint,
        }
        override = self.coordinator.setpoint_limit_override(self._mac)
        return override.get(field, band[field])

    async def async_set_native_value(self, value: float) -> None:
        configuration = self.configuration
        if configuration is None:
            raise HomeAssistantError("Device configuration is unavailable")
        desc = self.entity_description
        # The device silently drops a write that breaks heat<=cool ordering; reject it up front.
        bound = self._effective_limit(configuration, desc.bound_field)
        if bound is not None:
            if desc.bound_is_upper and value > bound:
                raise ServiceValidationError(
                    f"Can't set {desc.key.replace('_', ' ')} to {value:g} °F: the heat band must "
                    f"stay at or below the cool band ({bound:g} °F). Raise the cool limit first."
                )
            if not desc.bound_is_upper and value < bound:
                raise ServiceValidationError(
                    f"Can't set {desc.key.replace('_', ' ')} to {value:g} °F: the cool band must "
                    f"stay at or above the heat band ({bound:g} °F). Lower the heat limit first."
                )
        try:
            await self.coordinator.async_write_setpoint_limit(
                self._mac, configuration, field=desc.field, value=value
            )
        except ResideoError as err:
            raise HomeAssistantError(
                f"Failed to set {desc.key}: {err}"
            ) from err
        await self._async_post_write({"native_value": value})
