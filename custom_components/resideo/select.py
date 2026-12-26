"""Select platform for the Resideo integration.

Display selects are keys of blocks in ``/configuration`` that are written whole
(``ResideoDisplaySettingEntity``): **Auto-brightness offset**, **Idle screen style**,
**Idle screen color** and **Idle screen contrast**. Their options are the app's, each set in the app on a Denali_S1200 and
read back from ``/configuration`` (2026-12-25).

Per accessory: a remote room-sensor's **Occupancy sensitivity** (``accessoryValue`` ``sensitivity`` →
read ``OccupancySensitivity``; ``resideo-api-spec.md`` §10).

Unlike the device switches, this setting is **eventually-consistent**: the API accepts the write
(``202``) but the battery-powered wireless sensor only applies it on its next check-in, so there is
no immediate read-back (§10.4). The entity therefore holds the chosen value optimistically and clears
it only once a later refresh actually reports it — there is **no reconcile timer** (a fixed delay
would wrongly snap the UI back before the sensor has checked in).
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .aioresideo.const import OCCUPANCY_SENSITIVITY_OPTIONS
from .aioresideo.exceptions import ResideoError
from .coordinator import ResideoConfigEntry, ResideoDataUpdateCoordinator
from .entity import (
    OptimisticWriteMixin,
    ResideoAccessoryEntity,
    ResideoDisplaySettingEntity,
    backlight_is_writable,
)

# Writes are commands; serialize service calls per platform (reads are pure push).
PARALLEL_UPDATES = 1


# Backlight.AutoLevel, by the app's names for it.
AUTO_BRIGHTNESS_OFFSETS = {2: "dimmer", 5: "normal", 8: "brighter"}
# IdleScreenConfiguration.CurrentSetting, by the app's "Style n". Each was set in the app and
# read back (2026-12-25); the numbers run from Style 7, not Style 1.
IDLE_SCREEN_STYLES = {
    2: "style_1", 3: "style_2", 4: "style_3", 5: "style_4",
    6: "style_5", 7: "style_6", 0: "style_7", 1: "style_8",
}
_STYLE_6 = 7
# CurrentColorSetting is the accent colour and its contrast in one number: each colour has
# three in a row, in the order of the app's contrast circles (with black, with white, tinted).
# The colours are listed in the order the app shows them, which is not the order of their
# numbers. All 21 were set in the app and read back.
IDLE_SCREEN_COLORS = {
    "grey": 10, "rust": 1, "gold": 16, "green": 7, "teal": 13, "blue": 19, "purple": 4,
}
IDLE_SCREEN_CONTRASTS = ("on_black", "on_white", "tinted")
# Style 6 has no accent, only a background, which the app offers where the contrasts are.
IDLE_SCREEN_BACKGROUNDS = {22: "black", 23: "white"}
# What the app was seen to save when a style change left the colour without a meaning: black
# on the way to Style 6, green tinted on the way back (twice).
_DEFAULT_ACCENT = 9
_DEFAULT_BACKGROUND = 22


def _accent(value: Any) -> tuple[int, int] | None:
    """``(the colour's first number, the contrast's place)`` of an accent, else ``None``."""
    if not isinstance(value, int) or not 1 <= value <= 21:
        return None
    place = (value - 1) % 3
    return value - place, place


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ResideoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Resideo selects (per remote room-sensor accessory)."""
    coordinator = entry.runtime_data
    entities: list[SelectEntity] = []
    for mac, data in coordinator.data.items():
        for room, accessory in data.rooms.air_sensor_accessories():
            if accessory.occupancy_sensitivity is not None:
                entities.append(
                    ResideoOccupancySensitivitySelect(coordinator, mac, room, accessory)
                )
        configuration = data.configuration
        if backlight_is_writable(configuration):
            entities.append(ResideoAutoBrightnessOffsetSelect(coordinator, mac))
        if {"CurrentSetting", "CurrentColorSetting"} <= set(configuration.idle_screen):
            entities.append(ResideoIdleScreenStyleSelect(coordinator, mac))
            entities.append(ResideoIdleScreenColorSelect(coordinator, mac))
            entities.append(ResideoIdleScreenContrastSelect(coordinator, mac))
    async_add_entities(entities)


class ResideoDisplaySelect(ResideoDisplaySettingEntity, SelectEntity):
    """A number of the backlight or the idle-screen block, by the app's name for it."""

    _attr_entity_category = EntityCategory.CONFIG
    _key: str
    _names: dict[int, str]

    def __init__(self, coordinator: ResideoDataUpdateCoordinator, mac: str) -> None:
        super().__init__(coordinator, mac, self._key, self._block, self._field)
        self._attr_translation_key = self._key

    @property
    def _offered(self) -> dict[int, str]:
        return self._names

    @property
    def options(self) -> list[str]:
        return list(self._offered.values())

    @property
    def current_option(self) -> str | None:
        return self._offered.get(self._value)

    def _also(self, value: int) -> dict[str, Any]:
        """Other keys of the block that have to change with this one."""
        return {}

    async def async_select_option(self, option: str) -> None:
        (value,) = (number for number, name in self._offered.items() if name == option)
        await self._async_write(value, **self._also(value))


class ResideoAutoBrightnessOffsetSelect(ResideoDisplaySelect):
    """The app's Auto-brightness Offset. The app shows it, and the thermostat reports it,
    only while auto-brightness is on; with it off this is unavailable."""

    _key = "auto_brightness_offset"
    _block = "backlight"
    _field = "AutoLevel"
    _names = AUTO_BRIGHTNESS_OFFSETS

    @property
    def available(self) -> bool:
        return super().available and bool(self._pending("AutoBacklightLevel"))


class ResideoIdleScreenStyleSelect(ResideoDisplaySelect):
    _key = "idle_screen_style"
    _block = "idle_screen"
    _field = "CurrentSetting"
    _names = IDLE_SCREEN_STYLES

    def _also(self, value: int) -> dict[str, Any]:
        # The colour has to be one the style has; the app's own defaults are used.
        color = self._pending("CurrentColorSetting")
        if value == _STYLE_6 and color not in IDLE_SCREEN_BACKGROUNDS:
            return {"CurrentColorSetting": _DEFAULT_BACKGROUND}
        if value != _STYLE_6 and color in IDLE_SCREEN_BACKGROUNDS:
            return {"CurrentColorSetting": _DEFAULT_ACCENT}
        return {}


class ResideoIdleScreenColorSelect(ResideoDisplaySelect):
    """The app's row of seven accent colours. Style 6 has none, so there it is unavailable."""

    _key = "idle_screen_color"
    _block = "idle_screen"
    _field = "CurrentColorSetting"
    _attr_options = list(IDLE_SCREEN_COLORS)

    @property
    def options(self) -> list[str]:
        return self._attr_options

    @property
    def available(self) -> bool:
        return super().available and self._pending("CurrentSetting") != _STYLE_6

    @property
    def current_option(self) -> str | None:
        accent = _accent(self._value)
        if accent is None:
            return None
        (name,) = (name for name, first in IDLE_SCREEN_COLORS.items() if first == accent[0])
        return name

    async def async_select_option(self, option: str) -> None:
        # The app puts the contrast back to tinted when a colour is picked. Here the two are
        # separate controls, so the contrast is kept; every combination was seen from the app.
        accent = _accent(self._value)
        place = accent[1] if accent else IDLE_SCREEN_CONTRASTS.index("tinted")
        await self._async_write(IDLE_SCREEN_COLORS[option] + place)


class ResideoIdleScreenContrastSelect(ResideoDisplaySelect):
    """The app's three contrast circles; on Style 6, its black and white backgrounds."""

    _key = "idle_screen_contrast"
    _block = "idle_screen"
    _field = "CurrentColorSetting"

    @property
    def _on_style_6(self) -> bool:
        return self._pending("CurrentSetting") == _STYLE_6

    @property
    def options(self) -> list[str]:
        if self._on_style_6:
            return list(IDLE_SCREEN_BACKGROUNDS.values())
        return list(IDLE_SCREEN_CONTRASTS)

    @property
    def current_option(self) -> str | None:
        if self._on_style_6:
            return IDLE_SCREEN_BACKGROUNDS.get(self._value)
        accent = _accent(self._value)
        return IDLE_SCREEN_CONTRASTS[accent[1]] if accent else None

    async def async_select_option(self, option: str) -> None:
        if self._on_style_6:
            (value,) = (n for n, name in IDLE_SCREEN_BACKGROUNDS.items() if name == option)
        else:
            accent = _accent(self._value) or _accent(_DEFAULT_ACCENT)
            value = accent[0] + IDLE_SCREEN_CONTRASTS.index(option)
        await self._async_write(value)


class ResideoOccupancySensitivitySelect(
    OptimisticWriteMixin, ResideoAccessoryEntity, SelectEntity
):
    """A remote sensor's occupancy-sensitivity select (optimistic, reconcile-on-report)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "occupancy_sensitivity"
    _attr_options = list(OCCUPANCY_SENSITIVITY_OPTIONS)
    # Sensitivity is eventually-consistent (applied at the battery sensor's next check-in), so
    # there is NO reconcile timer — a fixed delay would wrongly snap the UI back before the
    # sensor has checked in. The optimistic value is held until a refresh reports it (e.g. the
    # periodic reconnect resync, or a Sensor push that carries it).
    _reconcile_delay = None

    def __init__(
        self,
        coordinator: ResideoDataUpdateCoordinator,
        mac: str,
        room,
        accessory,
    ) -> None:
        super().__init__(
            coordinator, mac, room.id, accessory.accessory_id, room.name, accessory.model
        )
        self._attr_unique_id = (
            f"{mac}_room{room.id}_acc{accessory.accessory_id}_occupancy_sensitivity"
        )

    def _confirmed_values(self) -> dict[str, Any] | None:
        accessory = self.accessory
        if accessory is None:
            return None
        return {"current_option": accessory.occupancy_sensitivity}

    @callback
    def _on_optimistic_cleared(self, key: str) -> None:
        self.coordinator.accessory_override(self._mac, self._accessory_id).pop(
            "sensitivity", None
        )

    @property
    def current_option(self) -> str | None:
        if "current_option" in self._optimistic:
            return self._optimistic["current_option"]
        accessory = self.accessory
        return accessory.occupancy_sensitivity if accessory else None

    async def async_select_option(self, option: str) -> None:
        accessory = self.accessory
        if accessory is None:
            raise HomeAssistantError("Accessory is unavailable")
        # Full-body write composed from the accessory's shared overrides (carries the current
        # excludes; see ResideoDataUpdateCoordinator.async_write_accessory_value).
        try:
            await self.coordinator.async_write_accessory_value(
                self._mac, self._accessory_id, accessory, field="sensitivity", value=option
            )
        except ResideoError as err:
            raise HomeAssistantError(f"Failed to set occupancy sensitivity: {err}") from err
        await self._async_post_write({"current_option": option})
