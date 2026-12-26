"""Coordinator behavior: push merges, resync triggers, error surfacing, failure isolation."""

from __future__ import annotations

import asyncio
import base64
import logging
from copy import deepcopy

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.resideo.aioresideo import (
    ResideoChangeConfirm,
    ResideoLiveFeed,
    ResideoUnknownEvent,
)
from custom_components.resideo.aioresideo.exceptions import (
    ResideoAuthError,
    ResideoConnectionError,
    ResideoUnavailableError,
)
from custom_components.resideo.const import CLOUD_UNAVAILABLE_ISSUE, DOMAIN

from .conftest import MAC, advance_time, eid, load_fixture_json, setup_integration

MAC2 = "112233445566"


def _live(property_name: str, value) -> ResideoLiveFeed:
    return ResideoLiveFeed(MAC, property_name, value, None)


async def test_live_feed_updates_entity_state(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    assert hass.states.get(temp).state == "76.0"

    stream = mock_api.streams[0]
    stream.on_event(_live("DisplayedIndoorTemperature", {"Value": 80.0, "Sensor": "Ok"}))
    await hass.async_block_till_done()

    assert hass.states.get(temp).state == "80.0"


async def test_setpoint_push_updates_climate(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    climate = eid(hass, "climate", f"{MAC}_climate")
    assert hass.states.get(climate).attributes["temperature"] == 76.0

    mock_api.streams[0].on_event(
        _live("Setpoint", {"CoolSetpoint": 71.0, "HeatSetpoint": 62.0, "Status": "PermanentHold"})
    )
    await hass.async_block_till_done()

    assert hass.states.get(climate).attributes["temperature"] == 71.0


async def test_change_confirm_success_schedules_debounced_resync(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.async_get_device.reset_mock()
    stream = mock_api.streams[0]

    # A burst of confirmations coalesces into ONE resync after the debounce window.
    for _ in range(3):
        stream.on_event(ResideoChangeConfirm(MAC, "tx", "changeSetpoint", "AppInitiated", True))
    await hass.async_block_till_done()
    assert mock_api.async_get_device.call_count == 0  # debounced, not immediate

    await advance_time(hass, 4)
    assert mock_api.async_get_device.call_count == 1


async def test_change_confirm_failure_does_not_resync(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.async_get_device.reset_mock()
    mock_api.streams[0].on_event(
        ResideoChangeConfirm(MAC, "tx", "changeSetpoint", "AppInitiated", False)
    )
    await advance_time(hass, 4)
    assert mock_api.async_get_device.call_count == 0


async def test_a_rejected_change_is_logged_without_the_mac(
    hass: HomeAssistant, init_integration, mock_api, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning is in the log at the default level, and logs are posted in issues."""
    mock_api.streams[0].on_event(
        ResideoChangeConfirm(MAC, "tx", "changeSetpoint", "AppInitiated", False)
    )
    assert "rejected change changeSetpoint (txn=tx) for thermostat 1" in caplog.text
    assert MAC not in caplog.text


async def test_unmerged_live_feed_schedules_resync(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.async_get_device.reset_mock()
    mock_api.streams[0].on_event(_live("ScheduleStatus", {"Value": "Running"}))
    await advance_time(hass, 4)
    assert mock_api.async_get_device.call_count == 1


async def test_stream_error_marks_unavailable_then_push_recovers(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    stream = mock_api.streams[0]

    stream.on_error(ResideoConnectionError("socket dropped"))
    await hass.async_block_till_done()
    assert hass.states.get(temp).state == "unavailable"

    stream.on_event(_live("DisplayedIndoorTemperature", {"Value": 79.0}))
    await hass.async_block_till_done()
    assert hass.states.get(temp).state == "79.0"


async def test_stream_refusal_raises_the_repair(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """The stream is the primary data path, so during a cloud refusal it is usually what
    notices first — its negotiate is on the same host that is doing the refusing."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    mock_api.streams[0].on_error(
        ResideoUnavailableError(
            "POST .../ds-notification-service/Hub/negotiate -> 503",
            service_message="The API is temporarily down for planned maintenance.",
        )
    )
    await hass.async_block_till_done()

    assert hass.states.get(temp).state == "unavailable"
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{CLOUD_UNAVAILABLE_ISSUE}_{init_integration.entry_id}"
    )
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR


async def test_a_503_on_a_best_effort_read_is_not_swallowed(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """Rooms / configuration / priority are best-effort and their errors are normally ignored —
    but ResideoUnavailableError is a ResideoApiError, so without an explicit re-raise a refusal
    would masquerade as "this thermostat has no room sensors". Those reads are on API v1 while
    the shadow is on v2, so a version-scoped refusal would do exactly that.
    """
    coordinator = init_integration.runtime_data
    mock_api.async_get_rooms.side_effect = ResideoUnavailableError(
        "GET .../v1/devices/thermostats/x/group/0/rooms -> 503", service_message=None
    )

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"{CLOUD_UNAVAILABLE_ISSUE}_{init_integration.entry_id}"
    )


async def test_stream_auth_error_starts_reauth(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    mock_api.streams[0].on_error(ResideoAuthError("token revoked"))
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(flow["context"]["source"] == "reauth" for flow in flows)


async def test_reconnect_resync_refreshes_data(
    hass: HomeAssistant, init_integration, mock_api, device_shadow
) -> None:
    """The stream's on_connected hook re-reads REST so missed changes land."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    device_shadow["Reported"]["DisplayedIndoorTemperature"] = 68.0  # changed while offline

    await mock_api.streams[0].on_connected()
    await hass.async_block_till_done()

    assert hass.states.get(temp).state == "68.0"


async def test_one_failed_resync_on_reconnect_keeps_the_state(
    hass: HomeAssistant, init_integration, mock_api, shadows, device_shadow
) -> None:
    """The re-read on a reconnect fails once and works three seconds later: nothing goes
    unavailable (issue #25)."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    before = hass.states.get(temp).state
    shadows[MAC] = ResideoConnectionError("timed out")

    await mock_api.streams[0].on_connected()
    await hass.async_block_till_done()

    assert init_integration.runtime_data.last_update_success
    assert hass.states.get(temp).state == before

    device_shadow["Reported"]["DisplayedIndoorTemperature"] = 68.0
    shadows[MAC] = device_shadow
    await advance_time(hass, 4)
    assert hass.states.get(temp).state == "68.0"


async def test_two_streams_reconnecting_together_both_ride_out_a_failed_resync(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """An account with two locations has two streams, and they reconnect together. Their
    re-reads run one after the other, and the first to fail must not use up the allowance of
    the second, which was already waiting."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    before = hass.states.get(temp).state

    async def fail_after_a_moment(_mac: str) -> None:
        await asyncio.sleep(0)  # lets the second reconnect start before the first read fails
        raise ResideoConnectionError("timed out")

    mock_api.async_get_device.side_effect = fail_after_a_moment
    stream = mock_api.streams[0]
    await asyncio.gather(stream.on_connected(), stream.on_connected())
    await hass.async_block_till_done()

    assert init_integration.runtime_data.last_update_success
    assert hass.states.get(temp).state == before


async def test_a_second_failed_resync_after_a_reconnect_is_reported(
    hass: HomeAssistant, init_integration, mock_api, shadows
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    shadows[MAC] = ResideoConnectionError("api down")

    await mock_api.streams[0].on_connected()
    await advance_time(hass, 4)

    assert not init_integration.runtime_data.last_update_success
    assert hass.states.get(temp).state == "unavailable"


async def test_one_failing_device_keeps_others_and_its_own_previous_data(
    hass: HomeAssistant, mock_config_entry, mock_api, accounts_data, shadows, device_shadow
) -> None:
    # Add a second thermostat to the account graph before setup.
    gid = base64.b64encode(f"LyricThermostatDevice:{MAC2}".encode()).decode()
    location = accounts_data["data"]["consumerUsers"][0]["consumerAccount"]["locations"][0]
    location["consumerDevices"].append(
        {
            "id": "cd2",
            "name": "Upstairs",
            "device": {"deviceId": MAC2, "globalDeviceType": "Denali_S1200", "id": gid},
        }
    )
    shadow2 = deepcopy(device_shadow)
    shadow2["DeviceId"] = MAC2
    shadow2["Reported"]["DeviceName"] = "Upstairs"
    shadows[MAC2] = shadow2

    await setup_integration(hass, mock_config_entry, mock_api)
    temp1 = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    temp2 = eid(hass, "sensor", f"{MAC2}_indoor_temperature")
    assert hass.states.get(temp2).state == "76.0"

    # Device 2 now fails its shadow read; device 1 changes.
    shadows[MAC2] = ResideoConnectionError("device 2 unreachable")
    device_shadow["Reported"]["DisplayedIndoorTemperature"] = 74.0
    coordinator = mock_config_entry.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success  # partial failure is not a global failure
    assert hass.states.get(temp1).state == "74.0"  # fresh
    assert hass.states.get(temp2).state == "76.0"  # previous snapshot retained


async def test_all_devices_failing_marks_update_failed(
    hass: HomeAssistant, init_integration, mock_api, shadows
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    shadows[MAC] = ResideoConnectionError("api down")

    coordinator = init_integration.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert hass.states.get(temp).state == "unavailable"
    # The text shown on the integration's card names the thermostat by its place.
    assert str(coordinator.last_exception) == "thermostat 1: api down"


async def test_remote_sensor_push_does_not_flap_thermostat(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """With one remote the cloud labels its push with the thermostat's ids. It must land on the
    remote's entities — not flip the thermostat's occupancy or overwrite its climate reading."""
    tstat_occ = eid(hass, "binary_sensor", f"{MAC}_occupancy")
    climate = eid(hass, "climate", f"{MAC}_climate")
    remote_temp = eid(hass, "sensor", f"{MAC}_room1_acc1_temperature")
    remote_occ = eid(hass, "binary_sensor", f"{MAC}_room1_acc1_occupancy")
    assert hass.states.get(tstat_occ).state == "on"
    assert hass.states.get(remote_occ).state == "off"

    push = load_fixture_json("live_sensor_remote.json")["Body"]
    mock_api.streams[0].on_event(_live(push["PropertyName"], push["Value"]))
    await hass.async_block_till_done()

    assert hass.states.get(remote_temp).state == "70.0"
    assert hass.states.get(remote_occ).state == "on"
    assert hass.states.get(tstat_occ).state == "on"  # unchanged
    assert hass.states.get(climate).attributes["current_temperature"] == 76.0  # unchanged


async def test_a_push_is_logged_with_its_private_values_blanked(
    hass: HomeAssistant, init_integration, mock_api, caplog: pytest.LogCaptureFixture
) -> None:
    """Debug logs are posted in issues, so a push goes into one the way it goes into the
    diagnostics file: without the serial number and the names somebody typed."""
    push = load_fixture_json("live_sensor_remote.json")["Body"]
    # The fixture's own values are placeholders that would prove nothing.
    serial = push["Value"]["AccessoryAttribute"]["SerialNumber"] = "made-up-serial"
    name = push["Value"]["AccessoryAttribute"]["Name"] = "Nursery"
    caplog.set_level(logging.DEBUG, logger="custom_components.resideo")

    mock_api.streams[0].on_event(_live(push["PropertyName"], push["Value"]))

    (line,) = [record.getMessage() for record in caplog.records if "LiveFeed" in record.message]
    assert line.startswith("LiveFeed thermostat 1 Sensor: ")
    assert "'AccessoryValue'" in line  # the readings are what the line is for
    assert serial not in line
    assert name not in line
    assert MAC not in line


async def test_a_notification_of_an_unknown_type_is_logged_with_its_private_values_blanked(
    hass: HomeAssistant, init_integration, mock_api, caplog: pytest.LogCaptureFixture
) -> None:
    """The log is the only place such a one shows up. Everything in it is made up, except the
    MAC: the account's other device, which the integration doesn't track."""
    other = "DDEEFFAABBCC"
    body = {"State": "On", "Name": "Nursery", "contactEmail": "a@example.com", "Text": f"{other}!"}
    caplog.set_level(logging.DEBUG, logger="custom_components.resideo")

    mock_api.streams[0].on_event(ResideoUnknownEvent(other, "SomethingElse", body))

    (line,) = [r.getMessage() for r in caplog.records if "SomethingElse" in r.getMessage()]
    assert line.startswith("Unknown notification an unknown thermostat SomethingElse: ")
    assert "'State': 'On'" in line
    for private in ("Nursery", "a@example.com", other):
        assert private not in line
