"""Climate entity: state mapping, services, hold-status parity, optimistic writes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.resideo.climate import RESIDEO_STATUS_TO_PRESET, ResideoClimate
from tests.homes import load_home

from .conftest import MAC, advance_time, eid, home_api, setup_integration

STRINGS = Path(__file__).parents[2] / "custom_components" / "resideo" / "strings.json"


@pytest.fixture
def climate_id(hass: HomeAssistant, init_integration) -> str:
    return eid(hass, "climate", f"{MAC}_climate")


async def test_state_mapping(hass: HomeAssistant, climate_id: str) -> None:
    state = hass.states.get(climate_id)
    assert state.state == HVACMode.COOL
    attrs = state.attributes
    assert attrs["current_temperature"] == 76.0
    assert attrs["current_humidity"] == 56
    assert attrs["temperature"] == 76.0  # cool setpoint in COOL mode
    assert attrs["fan_mode"] == "auto"
    assert attrs["fan_modes"] == ["auto", "Circulate", "on"]  # app order
    assert attrs[ATTR_HVAC_ACTION] == HVACAction.COOLING
    assert attrs["min_temp"] == 50.0
    assert attrs["max_temp"] == 90.0
    # Schedule is OFF -> only one reachable preset -> no preset selector offered
    # (and therefore no preset_mode attribute in the state).
    features = ClimateEntityFeature(attrs["supported_features"])
    assert not features & ClimateEntityFeature.PRESET_MODE
    assert "preset_mode" not in attrs
    assert features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert features & ClimateEntityFeature.FAN_MODE
    assert features & ClimateEntityFeature.TURN_OFF
    assert features & ClimateEntityFeature.TURN_ON
    # EmergencyHeat maps to no HA mode; the rest come from SystemSwitchCapabilities.
    assert state.attributes["hvac_modes"] == [
        HVACMode.OFF,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.HEAT_COOL,
    ]


async def test_location_name_from_account_graph(hass: HomeAssistant, climate_id: str) -> None:
    # accounts.json: the thermostat sits under the location named "Home".
    assert hass.states.get(climate_id).attributes["location"] == "Home"


def test_location_name_is_kept_out_of_history() -> None:
    # Home Assistant's recorder drops what an entity class lists here.
    assert "location" in ResideoClimate._unrecorded_attributes


async def test_turn_off_and_on_services(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": climate_id}, blocking=True
    )
    mock_api.async_set_system_switch.assert_awaited_with(MAC, "Off")
    assert hass.states.get(climate_id).state == HVACMode.OFF  # optimistic

    await hass.services.async_call(
        "climate", "turn_on", {"entity_id": climate_id}, blocking=True
    )
    # The ClimateEntity default picks the first of (heat_cool, heat, cool) available.
    mock_api.async_set_system_switch.assert_awaited_with(MAC, "Auto")


async def test_set_temperature_with_schedule_off_uses_permanent_hold(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "temperature": 74},
        blocking=True,
    )
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 74.0, status="PermanentHold"
    )
    assert hass.states.get(climate_id).attributes["temperature"] == 74.0  # optimistic


async def test_set_temperature_following_schedule_uses_temporary_hold(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    device_shadow["Reported"]["ScheduleEnabled"] = True
    device_shadow["Reported"]["Setpoint"]["SetpointStatus"] = "NoHold"
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "temperature": 74},
        blocking=True,
    )
    # App parity: while following the schedule, a setpoint change is a temporary hold.
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 74.0, status="TemporaryHold"
    )
    assert hass.states.get(climate_id).attributes["preset_mode"] == "temporary_hold"


async def test_set_temperature_range_in_auto(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": climate_id, "hvac_mode": HVACMode.HEAT_COOL},
        blocking=True,
    )
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "target_temp_low": 64, "target_temp_high": 78},
        blocking=True,
    )
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 78.0, status="PermanentHold"
    )
    mock_api.async_set_heat_setpoint.assert_awaited_once_with(
        MAC, 64.0, status="PermanentHold"
    )
    attrs = hass.states.get(climate_id).attributes
    assert attrs["target_temp_low"] == 64.0
    assert attrs["target_temp_high"] == 78.0


async def test_set_temperature_while_off_is_rejected(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": climate_id}, blocking=True
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": climate_id, "temperature": 74},
            blocking=True,
        )
    mock_api.async_set_cool_setpoint.assert_not_awaited()
    mock_api.async_set_heat_setpoint.assert_not_awaited()


async def test_unsettable_preset_is_rejected(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    # Schedule ON so the preset selector exists and OUR validation (not HA's feature
    # gate) is what rejects the read-only vacation preset.
    device_shadow["Reported"]["ScheduleEnabled"] = True
    device_shadow["Reported"]["Setpoint"]["SetpointStatus"] = "NoHold"
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")
    assert hass.states.get(climate_id).attributes["preset_mode"] == "none"

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": climate_id, "preset_mode": "vacation"},
            blocking=True,
        )
    mock_api.async_set_hold.assert_not_awaited()

    # The settable holds go through (PUT hold).
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": climate_id, "preset_mode": "permanent_hold"},
        blocking=True,
    )
    mock_api.async_set_hold.assert_awaited_once_with(MAC, "PermanentHold")


async def test_optimistic_fan_mode_held_until_confirmed(
    hass: HomeAssistant, climate_id: str, mock_api, device_shadow
) -> None:
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": climate_id, "fan_mode": "on"},
        blocking=True,
    )
    mock_api.async_set_fan.assert_awaited_once_with(MAC, "On")
    assert hass.states.get(climate_id).attributes["fan_mode"] == "on"

    # The debounced resync still reads the OLD shadow -> the optimistic value must hold.
    await advance_time(hass, 4)
    assert hass.states.get(climate_id).attributes["fan_mode"] == "on"

    # The device applies; the reconcile refresh confirms and the UI stays converged.
    device_shadow["Reported"]["FanSwitch"] = {"Position": "On"}
    await advance_time(hass, 11)
    assert hass.states.get(climate_id).attributes["fan_mode"] == "on"


async def test_hvac_action_off_and_fan(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    # System off, but the blower is running (fan set to On) -> report FAN, not OFF.
    device_shadow["Reported"]["SystemSwitch"] = "Off"
    device_shadow["Reported"]["OperationStatus"]["Mode"] = "EquipmentOff"
    device_shadow["Reported"]["OperationStatus"]["FanRequest"] = True
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")

    assert hass.states.get(climate_id).attributes[ATTR_HVAC_ACTION] == HVACAction.FAN


async def test_emergency_heat_reads_as_heat(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    device_shadow["Reported"]["SystemSwitch"] = "EmergencyHeat"
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")

    assert hass.states.get(climate_id).state == HVACMode.HEAT
    # ... and the emergency-heat switch carries the distinction.
    switch_id = eid(hass, "switch", f"{MAC}_emergency_heat")
    assert hass.states.get(switch_id).state == "on"


def test_every_preset_has_a_name() -> None:
    """An untranslated preset shows Home Assistant's generic name: "none" read as "None",
    which looks like "no change" but cancels the hold and resumes the schedule."""
    names = json.loads(STRINGS.read_text())["entity"]["climate"]["thermostat"][
        "state_attributes"
    ]["preset_mode"]["state"]
    assert set(RESIDEO_STATUS_TO_PRESET.values()) <= set(names)
    assert names["none"] == "Follow schedule"


async def test_fahrenheit_faceplate_gets_whole_degrees(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """jasper-t5-x2 accepted 72.1 and 71.1 and pushed back 72 and 71: send what it keeps."""
    api = home_api(load_home("jasper-t5-x2"))
    await setup_integration(hass, mock_config_entry, api)
    climate_id = eid(hass, "climate", f"{api.macs[1]}_climate")
    assert hass.states.get(climate_id).state == HVACMode.HEAT_COOL

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "target_temp_low": 71.4, "target_temp_high": 74.6},
        blocking=True,
    )
    api.async_set_heat_setpoint.assert_awaited_once_with(
        api.macs[1], 71.0, status="PermanentHold"
    )
    api.async_set_cool_setpoint.assert_awaited_once_with(
        api.macs[1], 75.0, status="PermanentHold"
    )
    attrs = hass.states.get(climate_id).attributes
    assert attrs["target_temp_low"] == 71.0
    assert attrs["target_temp_high"] == 75.0


async def test_a_half_degree_rounds_up(hass: HomeAssistant, mock_config_entry) -> None:
    """22.5 °C is exactly 72.5 °F. Python's round() takes a half to the even number, which
    sent 72 and showed 22.2 °C for a setpoint of 22.5."""
    api = home_api(load_home("jasper-t5-x2"))
    await setup_integration(hass, mock_config_entry, api)
    climate_id = eid(hass, "climate", f"{api.macs[1]}_climate")

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "target_temp_low": 72.5, "target_temp_high": 76.5},
        blocking=True,
    )
    api.async_set_heat_setpoint.assert_awaited_once_with(
        api.macs[1], 73.0, status="PermanentHold"
    )
    api.async_set_cool_setpoint.assert_awaited_once_with(
        api.macs[1], 77.0, status="PermanentHold"
    )
