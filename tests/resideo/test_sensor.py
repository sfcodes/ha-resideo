"""Sensor entities: values, and the temperature-unit handling for F and C devices."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.resideo.const import DOMAIN
from tests.homes import load_home

from .conftest import MAC, eid, home_api, setup_integration


async def test_sensor_values(hass: HomeAssistant, init_integration) -> None:
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_indoor_temperature")).state == "76.0"
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_outdoor_temperature")).state == "82.0"
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_indoor_humidity")).state == "56"
    # CO2 / TVOC come off the built-in thermostat accessory in /group/0/rooms.
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_co2")).state == "425.0"
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_tvoc")).state == "5.0"
    # Remote room sensor (sub-device).
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_room1_acc1_temperature")).state == "74.0"
    assert (
        hass.states.get(eid(hass, "sensor", f"{MAC}_room1_acc1_battery_status")).state == "Ok"
    )


async def test_fahrenheit_device_units(hass: HomeAssistant, init_integration) -> None:
    state = hass.states.get(eid(hass, "sensor", f"{MAC}_indoor_temperature"))
    # US-customary HA + °F native -> shown as-is.
    assert state.attributes["unit_of_measurement"] == "°F"
    assert state.state == "76.0"
    climate = hass.states.get(eid(hass, "climate", f"{MAC}_climate"))
    assert climate.attributes["current_temperature"] == 76.0


async def test_celsius_faceplate_still_reports_fahrenheit(
    hass: HomeAssistant, mock_config_entry, mock_api, configuration_data
) -> None:
    """API payloads are °F even when ``TemperatureUnits`` says "C" (issue #2).

    ``TemperatureUnits`` is display-unit metadata only (verified live — see
    ``ResideoConfiguration.temperature_units``); declaring °C native here double-converts:
    a 26.7 °C room reported as 80 would show 176 °F.
    """
    configuration_data["Reported"]["TemperatureUnits"] = "C"
    await setup_integration(hass, mock_config_entry, mock_api)

    state = hass.states.get(eid(hass, "sensor", f"{MAC}_indoor_temperature"))
    assert state.attributes["unit_of_measurement"] == "°F"
    assert float(state.state) == 76.0  # native °F, shown as-is (US system)

    remote = hass.states.get(eid(hass, "sensor", f"{MAC}_room1_acc1_temperature"))
    assert float(remote.state) == 74.0

    climate = hass.states.get(eid(hass, "climate", f"{MAC}_climate"))
    assert climate.attributes["current_temperature"] == 76.0


async def test_outdoor_temperature_follows_the_account_country(
    hass: HomeAssistant, mock_config_entry, mock_api, accounts_data, device_shadow
) -> None:
    """Outdoor temperature arrives in the account country's unit, unlike everything else (#7).

    A Canadian account reports 15 °C outdoors as ``15.0``. Declaring it °F showed -9.4 °C.
    """
    accounts_data["data"]["countryCode"] = "CA"
    device_shadow["Reported"]["DisplayedOutdoorTemperature"] = 15.0
    await setup_integration(hass, mock_config_entry, mock_api)

    outdoor = hass.states.get(eid(hass, "sensor", f"{MAC}_outdoor_temperature"))
    assert outdoor.attributes["unit_of_measurement"] == "°F"  # US-customary HA display
    assert float(outdoor.state) == 59.0  # 15 °C, converted once
    # Indoor is still °F on the wire, whatever the country.
    indoor = hass.states.get(eid(hass, "sensor", f"{MAC}_indoor_temperature"))
    assert float(indoor.state) == 76.0


async def test_outdoor_temperature_is_fahrenheit_for_us_accounts(
    hass: HomeAssistant, init_integration
) -> None:
    outdoor = hass.states.get(eid(hass, "sensor", f"{MAC}_outdoor_temperature"))
    assert float(outdoor.state) == 82.0  # native °F, shown as-is


async def test_diagnostic_sensors(hass: HomeAssistant, init_integration) -> None:
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_firmware_version")).state == "01.3605.740"
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_equipment_status")).state == "Cool"
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_setpoint_status")).state == "PermanentHold"
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_fault_count")).state == "0"


async def test_duct_probes_appear_where_the_thermostat_reports_them(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """A home with probes on its equipment interface module, captured while cooling."""
    api = home_api(load_home("elitepro-s1200-eim-redlink"))
    await setup_integration(hass, mock_config_entry, api)
    (mac,) = api.macs

    discharge = hass.states.get(eid(hass, "sensor", f"{mac}_discharge_air_temperature"))
    assert float(discharge.state) == pytest.approx(48.1, abs=0.05)
    assert discharge.attributes["unit_of_measurement"] == "°F"
    air_return = hass.states.get(eid(hass, "sensor", f"{mac}_return_air_temperature"))
    assert float(air_return.state) == pytest.approx(74.5, abs=0.05)


async def test_no_duct_probes_no_duct_sensors(hass: HomeAssistant, mock_config_entry) -> None:
    api = home_api(load_home("elitepro-s1200-redlink"))
    await setup_integration(hass, mock_config_entry, api)

    registry = er.async_get(hass)
    for mac in api.macs:
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_indoor_temperature")
        assert not registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_discharge_air_temperature")
        assert not registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_return_air_temperature")


async def test_no_indoor_humidity_no_humidity_sensor(hass: HomeAssistant, mock_config_entry) -> None:
    """Jasper_T5 thermostats report no DisplayedIndoorHumidity, so no tile is left at unknown."""
    api = home_api(load_home("jasper-t5-x2"))
    await setup_integration(hass, mock_config_entry, api)

    registry = er.async_get(hass)
    for mac in api.macs:
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_indoor_temperature")
        assert not registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_indoor_humidity")


async def test_thermostat_readings_with_own_room_deselected(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The first thermostat controls from remote rooms but still reports its own readings."""
    api = home_api(load_home("elitepro-s1200-redlink-own-room-off"))
    await setup_integration(hass, mock_config_entry, api)
    mac = api.macs[0]

    temp = hass.states.get(eid(hass, "sensor", f"{mac}_thermostat_temperature"))
    humidity = hass.states.get(eid(hass, "sensor", f"{mac}_thermostat_humidity"))
    assert float(temp.state) == 74.43
    assert temp.attributes["unit_of_measurement"] == "°F"
    assert float(humidity.state) == 40
    assert humidity.attributes["unit_of_measurement"] == "%"
    assert float(hass.states.get(eid(hass, "sensor", f"{mac}_indoor_temperature")).state) == 72
    assert float(hass.states.get(eid(hass, "sensor", f"{mac}_indoor_humidity")).state) == 39


async def test_no_thermostat_accessory_no_local_readings(
    hass: HomeAssistant, mock_config_entry
) -> None:
    api = home_api(load_home("jasper-t5-x2"))
    await setup_integration(hass, mock_config_entry, api)
    registry = er.async_get(hass)
    for mac in api.macs:
        assert not registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_thermostat_temperature")
        assert not registry.async_get_entity_id("sensor", DOMAIN, f"{mac}_thermostat_humidity")
