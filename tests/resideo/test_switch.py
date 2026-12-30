"""Switch entities: device settings, emergency heat, and the accessory full-body compose."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.resideo.const import DOMAIN
from tests.homes import load_home

from .conftest import MAC, eid, home_api, load_fixture_json, setup_integration

# The Guest Room remote air sensor in rooms.json.
ACCESSORY_SWITCH_UID = f"{MAC}_room1_acc1_exclude_motion"
SENSITIVITY_UID = f"{MAC}_room1_acc1_occupancy_sensitivity"


async def test_device_switch_states(hass: HomeAssistant, init_integration) -> None:
    # FeelsLikeEnabled=true / ScheduleEnabled=false / ActiveAdaptiveRecoveryMode set (fixture).
    assert hass.states.get(eid(hass, "switch", f"{MAC}_feels_like")).state == "on"
    assert hass.states.get(eid(hass, "switch", f"{MAC}_schedule")).state == "off"
    assert hass.states.get(eid(hass, "switch", f"{MAC}_adaptive_recovery")).state == "on"
    assert hass.states.get(eid(hass, "switch", f"{MAC}_emergency_heat")).state == "off"


async def test_feels_like_toggle_is_optimistic(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    switch_id = eid(hass, "switch", f"{MAC}_feels_like")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    mock_api.async_set_feels_like.assert_awaited_once_with(MAC, False)
    assert hass.states.get(switch_id).state == "off"  # optimistic (shadow still true)


async def test_emergency_heat_maps_to_system_switch(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    switch_id = eid(hass, "switch", f"{MAC}_emergency_heat")
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    mock_api.async_set_system_switch.assert_awaited_with(MAC, "EmergencyHeat")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    # Off lands on Heat (a heat-family mode), not the prior mode.
    mock_api.async_set_system_switch.assert_awaited_with(MAC, "Heat")


async def test_accessory_exclude_sends_full_body(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    switch_id = eid(hass, "switch", ACCESSORY_SWITCH_UID)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    # The full accessoryValue body: the changed flag plus the echoed current values.
    mock_api.async_set_accessory_value.assert_awaited_once_with(
        MAC, 1, sensitivity="Medium", exclude_motion=True, exclude_temp=False
    )
    assert hass.states.get(switch_id).state == "on"


async def test_pending_writes_compose_not_clobber(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """Two writes inside the ~2 s read-back window must compose via the shared overrides.

    Without them, the sensitivity write would echo exclude_motion=False from the stale
    shadow and silently revert the first write.
    """
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": eid(hass, "switch", ACCESSORY_SWITCH_UID)},
        blocking=True,
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": eid(hass, "select", SENSITIVITY_UID), "option": "High"},
        blocking=True,
    )
    assert mock_api.async_set_accessory_value.await_count == 2
    second_call = mock_api.async_set_accessory_value.await_args_list[1]
    assert second_call.kwargs == {
        "sensitivity": "High",
        "exclude_motion": True,  # the not-yet-confirmed first write is carried, not clobbered
        "exclude_temp": False,
    }


async def test_sensitivity_select_holds_until_reported(
    hass: HomeAssistant, init_integration, mock_api, rooms_data
) -> None:
    """Sensitivity is eventually-consistent: no reconcile snap-back, cleared on report."""
    select_id = eid(hass, "select", SENSITIVITY_UID)
    assert hass.states.get(select_id).state == "Medium"

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": select_id, "option": "High"},
        blocking=True,
    )
    assert hass.states.get(select_id).state == "High"  # optimistic

    # A refresh that still reports Medium must NOT snap the UI back.
    coordinator = init_integration.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(select_id).state == "High"

    # Once the sensor checks in and the cloud reports High, the override is released.
    rooms_data["Rooms"][1]["Accessories"][0]["AccessoryValue"]["OccupancySensitivity"] = "High"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(select_id).state == "High"
    assert coordinator.accessory_override(MAC, 1) == {}  # shared override cleared


def _confirmed_priority_writes(home: dict) -> list[dict]:
    """The ``priority`` bodies a home's thermostat accepted and confirmed, oldest first."""
    return [
        write["body"]
        for write in home["data"]["devices"][0]["writes"]
        if write["command"] == "priority" and (write.get("confirmation") or {}).get("success")
    ]


async def test_room_priority_sends_the_list_a_thermostat_confirmed(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The home reports room 2 deselected. Selecting it sends a list its thermostat confirmed."""
    home = load_home("elitepro-s1200-eim-redlink")
    confirmed = _confirmed_priority_writes(home)[0]
    api = home_api(home)
    await setup_integration(hass, mock_config_entry, api)
    (mac,) = api.macs
    room_2 = eid(hass, "switch", f"{mac}_room2_acc3_room_priority")
    assert hass.states.get(room_2).state == "off"
    assert hass.states.get(eid(hass, "switch", f"{mac}_room1_acc2_room_priority")).state == "on"
    assert hass.states.get(eid(hass, "switch", f"{mac}_room0_room_priority")).state == "on"

    await hass.services.async_call("switch", "turn_on", {"entity_id": room_2}, blocking=True)

    api.async_set_priority.assert_awaited_once_with(
        mac,
        confirmed["CurrentPriority"]["PriorityType"],
        confirmed["CurrentPriority"]["SelectedRooms"],
        status=confirmed["PriorityStatus"],
    )
    assert hass.states.get(room_2).state == "on"  # optimistic


async def test_room_priority_switches_compose_one_list(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """A second switch inside the read-back window carries the first, as the excludes do."""
    api = home_api(load_home("elitepro-s1200-eim-redlink"))
    await setup_integration(hass, mock_config_entry, api)
    (mac,) = api.macs

    for switch in (f"{mac}_room2_acc3_room_priority", f"{mac}_room1_acc2_room_priority"):
        await hass.services.async_call(
            "switch", "toggle", {"entity_id": eid(hass, "switch", switch)}, blocking=True
        )

    assert api.async_set_priority.await_args_list[1].args == (
        mac,
        "PickARoom",
        [0, 2, 3, 4, 5, 8, 9, 10, 11],  # room 2 in (still pending), room 1 out
    )


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        (("priority", "PriorityStatus"), "permanent hold"),
        # The hold the shadow keeps live, when /priority has not been re-read yet.
        (("shadow", "Reported", "Setpoint", "SetpointStatus"), "permanent hold"),
    ],
)
async def test_room_priority_sends_nothing_no_thermostat_has_confirmed(
    hass: HomeAssistant, mock_config_entry, missing: tuple[str, ...], reason: str
) -> None:
    """Only PickARoom on a permanent hold was confirmed. No capture reports another mode or
    hold, so each case takes the value away instead of typing one in."""
    home = load_home("elitepro-s1200-eim-redlink")
    block = home["data"]["devices"][0]
    for key in missing[:-1]:
        block = block[key]
    del block[missing[-1]]
    api = home_api(home)
    await setup_integration(hass, mock_config_entry, api)
    (mac,) = api.macs

    with pytest.raises(ServiceValidationError, match=reason):
        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": eid(hass, "switch", f"{mac}_room2_acc3_room_priority")},
            blocking=True,
        )
    api.async_set_priority.assert_not_awaited()


async def test_room_priority_needs_pick_a_room(hass: HomeAssistant, mock_config_entry) -> None:
    """What the thermostat reports changes after setup; nothing is sent without a mode."""
    api = home_api(load_home("elitepro-s1200-eim-redlink"))
    await setup_integration(hass, mock_config_entry, api)
    (mac,) = api.macs
    room_2 = eid(hass, "switch", f"{mac}_room2_acc3_room_priority")
    reported = mock_config_entry.runtime_data.data[mac].priority.attributes["Priority"]

    del reported["PriorityType"]  # no capture reports a mode other than PickARoom
    with pytest.raises(ServiceValidationError, match="PickARoom mode"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": room_2}, blocking=True)

    api.async_set_priority.assert_not_awaited()


async def test_no_room_priority_switches_without_a_reported_mode(
    hass: HomeAssistant, mock_config_entry
) -> None:
    home = load_home("elitepro-s1200-eim-redlink")
    del home["data"]["devices"][0]["priority"]["Priority"]["PriorityType"]
    api = home_api(home)
    await setup_integration(hass, mock_config_entry, api)
    (mac,) = api.macs

    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, f"{mac}_room2_acc3_exclude_motion")
    assert not registry.async_get_entity_id("switch", DOMAIN, f"{mac}_room2_acc3_room_priority")
    assert not registry.async_get_entity_id("switch", DOMAIN, f"{mac}_room0_room_priority")


async def test_the_thermostats_own_room_can_be_deselected_but_not_the_last_room(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The app deselected the thermostat's own room on this installation (2026-12-07) and the
    thermostat reported the two rooms left."""
    api = home_api(load_home("elitepro-s1200-redlink-own-room-off"))
    await setup_integration(hass, mock_config_entry, api)
    with_sensors, alone = api.macs
    rooms = [
        eid(hass, "switch", f"{with_sensors}_{room}_room_priority")
        for room in ("room0", "room1_acc1", "room2_acc2")
    ]
    assert [hass.states.get(room).state for room in rooms] == ["off", "on", "on"]

    await hass.services.async_call("switch", "turn_off", {"entity_id": rooms[1]}, blocking=True)
    # No thermostat has reported an empty list: the last room stays.
    with pytest.raises(ServiceValidationError, match="At least one room"):
        await hass.services.async_call("switch", "turn_off", {"entity_id": rooms[2]}, blocking=True)

    assert [call.args[2] for call in api.async_set_priority.await_args_list] == [[2]]
    # A thermostat with no room sensor has nothing to pick between.
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id("switch", DOMAIN, f"{alone}_room0_room_priority")


@pytest.mark.parametrize("state", ["off", "on"])
async def test_balance_room_temperature_uses_the_switch_position(
    hass, mock_config_entry, mock_api, device_shadow, state
) -> None:
    reported = device_shadow["Reported"]
    reported.update(load_fixture_json("balance.json")[state])
    # An enabled thermostat need not be asking the fan to run right now.
    reported["TbmResponse"]["RequestFan"] = False
    await setup_integration(hass, mock_config_entry, mock_api)
    entity_id = eid(hass, "switch", f"{MAC}_balance_room_temperature")
    switch = hass.states.get(entity_id)
    assert switch.attributes["friendly_name"].endswith("Balance room temperature")
    assert switch.state == state
    target = "on" if state == "off" else "off"
    await hass.services.async_call(
        "switch", f"turn_{target}", {"entity_id": entity_id}, blocking=True
    )
    mock_api.async_set_temperature_balance.assert_awaited_once_with(MAC, target == "on")
    assert hass.states.get(entity_id).state == target


@pytest.mark.parametrize("empty_rooms", [False, True])
async def test_no_balance_switch_without_a_room_selection(
    hass, mock_config_entry, mock_api, device_shadow, empty_rooms
) -> None:
    reported = device_shadow["Reported"]
    if empty_rooms:
        reported.update(load_fixture_json("balance.json")["off"])
        reported["TbmResponse"]["Rooms"] = []
    else:
        reported.pop("TbmResponse", None)
    await setup_integration(hass, mock_config_entry, mock_api)
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id("switch", DOMAIN, f"{MAC}_balance_room_temperature")
