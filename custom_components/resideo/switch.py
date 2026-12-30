"""Switch platform for the Resideo integration — writable boolean settings.

Device switches map to consumer-API commands verified live (``resideo-api-spec.md`` §4):
- **Feels Like** (``feelsLike`` → ``Reported.FeelsLikeEnabled``)
- **Balance Room Temperature** (``temperatureBalancingAndMonitoring`` → ``Reported.TbmResponse.SwitchPosition``)
- **Adaptive Recovery** (``adaptiveIntelligentRecovery`` ``Mode`` → ``Reported.ActiveAdaptiveRecoveryMode``)
- **Schedule** (``schedule/enabled`` → ``Reported.ScheduleEnabled``)

Per-accessory switches map to a remote room-sensor's aggregation flags (``accessoryValue`` →
``/group/0/rooms``; §10):
- **Exclude motion** (``excludeMotion`` → ``ExcludeMotion``)
- **Exclude temperature** (``excludeTemp`` → ``ExcludeTemp``)

Per-room switches choose the rooms the thermostat averages (``priority`` → ``/priority``
``SelectedRooms``), for a thermostat that has room sensors:
- **Priority** on each room sensor, **Thermostat room priority** on the thermostat

Writes are **optimistic + reconciled**, mirroring the climate entity: the consumer API is async
(``202`` = accepted, not applied) and the shadow lags a few seconds, so a successful write shows
immediately and is reconciled against the next refresh. (The exclude flags read back in ~10 s — §10.4
— so the standard reconcile timer fits; sensitivity, which is eventually-consistent, is a ``select``.)

Display switches are keys of blocks in ``/configuration`` that are written whole
(``ResideoDisplaySettingEntity``):
- **Auto-brightness** (``backlightConfiguration`` → ``Backlight.AutoBacklightLevel``)
- **Idle screen wakes on motion** (``displayConfiguration`` →
  ``IdleScreenConfiguration.MotionTriggerToHomeScreen``): the app's "Transition on Detection"
  when on, "Transition on Tap" when off
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .aioresideo import Resideo, ResideoAccessory
from .aioresideo.const import (
    ADAPTIVE_RECOVERY_INTELLIGENT,
    ADAPTIVE_RECOVERY_NONE,
    PRIORITY_PICK_A_ROOM,
    SETPOINT_PERMANENT_HOLD,
    SYSTEM_SWITCH_EMERGENCY_HEAT,
    SYSTEM_SWITCH_HEAT,
)
from .aioresideo.exceptions import ResideoError
from .coordinator import (
    ResideoConfigEntry,
    ResideoDataUpdateCoordinator,
    ResideoDeviceData,
)
from .entity import (
    OptimisticWriteMixin,
    ResideoAccessoryEntity,
    ResideoDisplaySettingEntity,
    ResideoEntity,
    backlight_is_writable,
)

# Writes are commands; serialize service calls per platform (reads are pure push).
PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class ResideoSwitchEntityDescription(SwitchEntityDescription):
    """A writable boolean device setting."""

    value_fn: Callable[[ResideoDeviceData], bool | None]
    set_fn: Callable[[Resideo, str, bool], Awaitable[Any]]
    exists_fn: Callable[[ResideoDeviceData], bool] = lambda _data: True


DEVICE_SWITCHES: tuple[ResideoSwitchEntityDescription, ...] = (
    ResideoSwitchEntityDescription(
        key="feels_like",
        translation_key="feels_like",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda d: d.thermostat.feels_like_enabled,
        set_fn=lambda api, mac, on: api.async_set_feels_like(mac, on),
    ),
    ResideoSwitchEntityDescription(
        key="balance_room_temperature",
        translation_key="balance_room_temperature",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda d: d.thermostat.temperature_balance_enabled,
        set_fn=lambda api, mac, on: api.async_set_temperature_balance(mac, on),
        exists_fn=lambda d: d.thermostat.temperature_balance_enabled is not None
        and d.thermostat.temperature_balance_rooms is not None,
    ),
    ResideoSwitchEntityDescription(
        key="adaptive_recovery",
        translation_key="adaptive_recovery",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda d: d.thermostat.adaptive_recovery_enabled,
        # on -> AdaptiveIntelligentRecovery, off -> None (the DelayedStartRecovery mode is not
        # expressible as a 2-state switch; a select could expose all three later).
        set_fn=lambda api, mac, on: api.async_set_adaptive_recovery(
            mac, ADAPTIVE_RECOVERY_INTELLIGENT if on else ADAPTIVE_RECOVERY_NONE
        ),
    ),
    ResideoSwitchEntityDescription(
        key="schedule",
        translation_key="schedule",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda d: d.thermostat.schedule_enabled,
        # ⚠️ Enabling makes the device follow the schedule period (setpoints jump + SetpointStatus
        # -> NoHold); disabling keeps the schedule's last setpoints. The climate setpoint reflects
        # whatever the device does after the toggle (no stateful re-assert here).
        set_fn=lambda api, mac, on: api.async_set_schedule_enabled(mac, on),
    ),
    ResideoSwitchEntityDescription(
        key="emergency_heat",
        translation_key="emergency_heat",
        # EmergencyHeat has no HA HVAC mode, so it is a switch instead. On -> systemSwitch
        # EmergencyHeat; off -> Heat (it's a heat-family mode, so "off" lands on Heat, not the
        # prior mode). The climate entity reads EmergencyHeat as Heat.
        value_fn=lambda d: d.thermostat.system_switch == SYSTEM_SWITCH_EMERGENCY_HEAT,
        set_fn=lambda api, mac, on: api.async_set_system_switch(
            mac, SYSTEM_SWITCH_EMERGENCY_HEAT if on else SYSTEM_SWITCH_HEAT
        ),
        exists_fn=lambda d: SYSTEM_SWITCH_EMERGENCY_HEAT
        in (d.configuration.system_switch_capabilities or []),
    ),
)


# (key, block of /configuration, key in the block)
DISPLAY_SWITCHES: tuple[tuple[str, str, str], ...] = (
    ("auto_brightness", "backlight", "AutoBacklightLevel"),
    ("idle_screen_motion_trigger", "idle_screen", "MotionTriggerToHomeScreen"),
)


@dataclass(frozen=True, kw_only=True)
class ResideoAccessorySwitchEntityDescription(SwitchEntityDescription):
    """A writable per-accessory boolean (a remote room-sensor aggregation flag)."""

    value_fn: Callable[[ResideoAccessory], bool]
    # The ``accessoryValue`` write key this flag drives ("exclude_motion" | "exclude_temp"); the
    # full body is always sent (no per-field merge), changing only this one.
    field: str


ACCESSORY_SWITCHES: tuple[ResideoAccessorySwitchEntityDescription, ...] = (
    ResideoAccessorySwitchEntityDescription(
        key="exclude_motion",
        translation_key="exclude_motion",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda a: a.exclude_motion,
        field="exclude_motion",
    ),
    ResideoAccessorySwitchEntityDescription(
        key="exclude_temperature",
        translation_key="exclude_temperature",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda a: a.exclude_temperature,
        field="exclude_temp",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ResideoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Resideo switches (device settings + per remote room-sensor flags)."""
    coordinator = entry.runtime_data
    entities: list[SwitchEntity] = []
    for mac, data in coordinator.data.items():
        entities.extend(
            ResideoSwitch(coordinator, mac, desc)
            for desc in DEVICE_SWITCHES
            if desc.exists_fn(data)
        )
        for room, accessory in data.rooms.air_sensor_accessories():
            # The full accessoryValue body must echo OccupancySensitivity, so only expose these
            # where the sensor reports it (the remote air sensors).
            if accessory.occupancy_sensitivity is not None:
                entities.extend(
                    ResideoAccessorySwitch(coordinator, mac, room, accessory, desc)
                    for desc in ACCESSORY_SWITCHES
                )
        # Picking rooms needs rooms to pick from: a thermostat with no room sensor has one.
        sensors = data.rooms.air_sensor_accessories()
        if sensors and data.priority.priority_type is not None:
            entities.extend(
                ResideoRoomPrioritySwitch(coordinator, mac, room, accessory)
                for room, accessory in sensors
            )
            entities.extend(
                ResideoThermostatRoomPrioritySwitch(coordinator, mac, room.id)
                for room in data.rooms.rooms
                if any(accessory.is_thermostat for accessory in room.accessories)
            )
        entities.extend(
            ResideoDisplaySwitch(coordinator, mac, key, block, field)
            for key, block, field in DISPLAY_SWITCHES
            if isinstance(getattr(data.configuration, block).get(field), bool)
            and (block != "backlight" or backlight_is_writable(data.configuration))
        )
    async_add_entities(entities)


class ResideoSwitch(OptimisticWriteMixin, ResideoEntity, SwitchEntity):
    """A writable device-setting switch (optimistic + reconciled; see ``OptimisticWriteMixin``)."""

    entity_description: ResideoSwitchEntityDescription

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        description: ResideoSwitchEntityDescription,
    ) -> None:
        super().__init__(coordinator, mac)
        self.entity_description = description
        self._attr_unique_id = f"{mac}_{description.key}"

    def _confirmed_values(self) -> dict[str, Any] | None:
        data = self._device_data
        if data is None:
            return None
        return {"is_on": self.entity_description.value_fn(data)}

    @property
    def is_on(self) -> bool | None:
        if "is_on" in self._optimistic:
            return self._optimistic["is_on"]
        data = self._device_data
        return self.entity_description.value_fn(data) if data else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        try:
            await self.entity_description.set_fn(self.coordinator.api, self._mac, on)
        except ResideoError as err:
            raise HomeAssistantError(
                f"Failed to set {self.entity_description.key}: {err}"
            ) from err
        await self._async_post_write({"is_on": on})


class ResideoDisplaySwitch(ResideoDisplaySettingEntity, SwitchEntity):
    """A boolean of the backlight or the idle-screen block (optimistic + reconciled)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        key: str,
        block: str,
        field: str,
    ) -> None:
        super().__init__(coordinator, mac, key, block, field)
        self._attr_translation_key = key

    @property
    def is_on(self) -> bool | None:
        return self._value

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_write(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_write(False)


class ResideoAccessorySwitch(OptimisticWriteMixin, ResideoAccessoryEntity, SwitchEntity):
    """A remote room-sensor exclude flag (optimistic + reconciled; ~10 s read-back)."""

    entity_description: ResideoAccessorySwitchEntityDescription

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        room,
        accessory: ResideoAccessory,
        description: ResideoAccessorySwitchEntityDescription,
    ) -> None:
        super().__init__(
            coordinator, mac, room.id, accessory.accessory_id, room.name, accessory.model
        )
        self.entity_description = description
        self._attr_unique_id = (
            f"{mac}_room{room.id}_acc{accessory.accessory_id}_{description.key}"
        )

    def _confirmed_values(self) -> dict[str, Any] | None:
        accessory = self.accessory
        if accessory is None:
            return None
        return {"is_on": self.entity_description.value_fn(accessory)}

    @callback
    def _on_optimistic_cleared(self, key: str) -> None:
        # Also release this flag's shared full-body override (see the coordinator helper).
        self.coordinator.accessory_override(self._mac, self._accessory_id).pop(
            self.entity_description.field, None
        )

    @property
    def is_on(self) -> bool | None:
        if "is_on" in self._optimistic:
            return self._optimistic["is_on"]
        accessory = self.accessory
        return self.entity_description.value_fn(accessory) if accessory else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        accessory = self.accessory
        if accessory is None:
            raise HomeAssistantError("Accessory is unavailable")
        # Full-body write composed from the accessory's shared overrides (changes only this flag,
        # echoing the current sensitivity + other exclude; see the coordinator helper).
        try:
            await self.coordinator.async_write_accessory_value(
                self._mac,
                self._accessory_id,
                accessory,
                field=self.entity_description.field,
                value=on,
            )
        except ResideoError as err:
            raise HomeAssistantError(
                f"Failed to set {self.entity_description.key}: {err}"
            ) from err
        await self._async_post_write({"is_on": on})


class _RoomPriority(OptimisticWriteMixin):
    """Whether one room is among those the thermostat averages (``SelectedRooms``).

    A thermostat has confirmed this command in one situation only: ``PickARoom`` on a permanent
    hold. The switch sends nothing outside it. In particular it never sends a hold status of its
    own choosing to a thermostat that is following its schedule, because nobody has recorded
    what that does to the schedule.
    """

    _room_id: int

    def _confirmed_values(self) -> dict[str, Any] | None:
        priority = self.priority
        if priority is None or priority.priority_type is None:
            return None
        return {"is_on": self._room_id in priority.selected_rooms}

    @callback
    def _on_optimistic_cleared(self, key: str) -> None:
        # Also release this room's shared full-list override (see the coordinator helper).
        self.coordinator.priority_override(self._mac).pop(self._room_id, None)

    @property
    def is_on(self) -> bool | None:
        if "is_on" in self._optimistic:
            return self._optimistic["is_on"]
        priority = self.priority
        if priority is None or priority.priority_type is None:
            return None  # a failed ``/priority`` read leaves nothing to say, not "off"
        return self._room_id in priority.selected_rooms

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        priority = self.priority
        if priority is None:
            raise HomeAssistantError("Room priority is unavailable")
        if priority.priority_type != PRIORITY_PICK_A_ROOM:
            raise ServiceValidationError(
                "Rooms can be picked from Home Assistant only in PickARoom mode, and the "
                f"thermostat reports {priority.priority_type or 'no mode'}. Change the mode in the "
                "Resideo Connect app first."
            )
        # ``/priority`` is re-read only at a resync. The hold in the shadow follows every
        # ``Setpoint`` push, so it is the one that knows the thermostat has just left its hold.
        device = self.device
        holds = (priority.priority_status, device.setpoint_status if device else None)
        other = [hold for hold in holds if hold != SETPOINT_PERMANENT_HOLD]
        if other:
            raise ServiceValidationError(
                "Rooms can be picked from Home Assistant only while the thermostat is on a "
                f"permanent hold (it reports {other[0] or 'no hold status'}). Use the Resideo "
                "Connect app for now."
            )
        # The thermostat's own room can be left out: an S1200 reported ``SelectedRooms`` without
        # it after the app deselected it (2026-12-07). No thermostat has reported an empty list.
        selected = set(self.coordinator.selected_rooms(self._mac, priority))
        selected = selected | {self._room_id} if on else selected - {self._room_id}
        if not selected:
            raise ServiceValidationError(
                "At least one room has to stay selected. Select another room first."
            )
        try:
            await self.coordinator.async_write_room_priority(
                self._mac, priority, room_id=self._room_id, selected=on
            )
        except ResideoError as err:
            raise HomeAssistantError(f"Failed to set room priority: {err}") from err
        await self._async_post_write({"is_on": on})


class ResideoRoomPrioritySwitch(_RoomPriority, ResideoAccessoryEntity, SwitchEntity):
    """Room priority for a room sensor's room, on the sensor's device."""

    _attr_translation_key = "room_priority"

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        room,
        accessory: ResideoAccessory,
    ) -> None:
        super().__init__(
            coordinator, mac, room.id, accessory.accessory_id, room.name, accessory.model
        )
        self._attr_unique_id = f"{mac}_room{room.id}_acc{accessory.accessory_id}_room_priority"


class ResideoThermostatRoomPrioritySwitch(_RoomPriority, ResideoEntity, SwitchEntity):
    """Room priority for the room the thermostat itself is in, on the thermostat's device."""

    _attr_translation_key = "thermostat_room_priority"

    def __init__(
        self, coordinator: ResideoDataUpdateCoordinator, mac: str, room_id: int
    ) -> None:
        super().__init__(coordinator, mac)
        self._room_id = room_id
        self._attr_unique_id = f"{mac}_room{room_id}_room_priority"
