"""Overlapping writes on entities that share OptimisticWriteMixin."""

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.resideo import entity
from custom_components.resideo.aioresideo import ResideoRooms
from tests.homes import load_home

from .conftest import eid, home_api, setup_integration


async def test_in_flight_refresh_cannot_clear_a_newer_write(
    hass: HomeAssistant, mock_config_entry
) -> None:
    api = home_api(load_home("elitepro-s1200-redlink"))
    await setup_integration(hass, mock_config_entry, api)
    coordinator = mock_config_entry.runtime_data
    mac, other_mac = api.macs
    switch = eid(hass, "switch", f"{mac}_feels_like")
    other_switch = eid(hass, "switch", f"{other_mac}_feels_like")
    assert hass.states.get(switch).state == "on"

    async def toggle(service: str) -> None:
        await hass.services.async_call("switch", service, {"entity_id": switch}, blocking=True)

    get_rooms = api.async_get_rooms

    async def get_rooms_during_toggle(device_mac: str) -> ResideoRooms:
        # The 10-second refresh reads the thermostat (Off) before fetching rooms.
        # The user can switch back on while that network request is pending.
        if device_mac == mac:
            await toggle("turn_on")
            assert hass.states.get(switch).state == "on"
        return await get_rooms(device_mac)

    with patch.object(entity, "async_call_later") as timer:
        await toggle("turn_off")
        # The first command has applied before its timer fires.
        api.captured[mac]["shadow"]["Reported"]["FeelsLikeEnabled"] = False
        await coordinator.async_refresh()
        assert hass.states.get(switch).state == "off"

        assert hass.states.get(other_switch).state == "on"
        api.captured[other_mac]["shadow"]["Reported"]["FeelsLikeEnabled"] = False
        with patch.object(api, "async_get_rooms", side_effect=get_rooms_during_toggle):
            await timer.call_args.args[2](None)
        # The refresh updates the other thermostat while preserving our newer write.
        assert hass.states.get(other_switch).state == "off"
        assert hass.states.get(switch).state == "on"

        # If the second command never takes effect, its own timer still wins.
        assert timer.call_count == 2
        await timer.call_args.args[2](None)
        assert hass.states.get(switch).state == "off"


async def test_superseded_and_unloaded_timers_do_not_refresh(hass, mock_config_entry) -> None:
    api = home_api(load_home("elitepro-s1200-redlink"))
    await setup_integration(hass, mock_config_entry, api)
    coordinator = mock_config_entry.runtime_data
    switch = eid(hass, "switch", f"{api.macs[0]}_feels_like")

    with patch.object(entity, "async_call_later") as timer:
        for service in ("turn_off", "turn_on"):
            await hass.services.async_call("switch", service, {"entity_id": switch}, blocking=True)
        first, second = timer.call_args_list

    with patch.object(coordinator, "async_refresh") as refresh:
        await first.args[2](None)
        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
        await second.args[2](None)
        refresh.assert_not_awaited()
