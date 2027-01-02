"""Coordinator behavior: push merges, resync triggers, error surfacing, failure isolation."""

from __future__ import annotations

import base64
import logging
from copy import deepcopy
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.resideo import coordinator as coordinator_module
from custom_components.resideo.aioresideo import (
    ResideoChangeConfirm,
    ResideoLiveFeed,
    ResideoUnknownEvent,
)
from custom_components.resideo.aioresideo.exceptions import (
    ResideoApiError,
    ResideoAuthError,
    ResideoConnectionError,
    ResideoUnavailableError,
)
from custom_components.resideo.const import CLOUD_UNAVAILABLE_ISSUE, DOMAIN

from .conftest import MAC, advance_time, eid, load_fixture_json, setup_integration

MAC2 = "112233445566"


RATE_LIMITED = ResideoApiError("GET .../x -> 429", status=429)


class Clock:
    """The time the coordinator's waits are measured by, moved together with HA's timers."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self.now = 1000.0

    async def advance(self, seconds: float) -> None:
        """Fire the timers set for up to ``seconds`` from when they were set."""
        self.now += seconds
        async_fire_time_changed(self._hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await self._hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
def clock(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(hass)
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: clock.now)
    monkeypatch.setattr(coordinator_module, "RESYNC_SPACING", 0)
    return clock


@pytest.fixture
async def two_locations(
    hass: HomeAssistant, mock_config_entry, mock_api, accounts_data, shadows, device_shadow, clock
) -> MockConfigEntry:
    """The integration set up on an account with one thermostat in each of two locations."""
    locations = accounts_data["data"]["consumerUsers"][0]["consumerAccount"]["locations"]
    other = deepcopy(locations[0])
    other["id"] = "location-2"
    device = other["consumerDevices"][0]["device"]
    device["deviceId"] = MAC2
    device["id"] = base64.b64encode(f"LyricThermostatDevice:{MAC2}".encode()).decode()
    other["consumerDevices"] = other["consumerDevices"][:1]
    locations.append(other)
    shadows[MAC2] = deepcopy(device_shadow)
    await setup_integration(hass, mock_config_entry, mock_api)
    return mock_config_entry


def _reads(mock_api) -> list[str]:
    """The thermostats read so far, in order."""
    return [call.args[0] for call in mock_api.async_get_device.await_args_list]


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
    hass: HomeAssistant, init_integration, mock_api, device_shadow, clock
) -> None:
    """The stream's on_connected hook has REST re-read so missed changes land."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    device_shadow["Reported"]["DisplayedIndoorTemperature"] = 68.0  # changed while offline

    await mock_api.streams[0].on_connected()
    await clock.advance(61)

    assert hass.states.get(temp).state == "68.0"


async def test_one_failed_resync_on_reconnect_keeps_the_state(
    hass: HomeAssistant, init_integration, mock_api, shadows, device_shadow, clock
) -> None:
    """The re-read on a reconnect fails once and works three seconds later: nothing goes
    unavailable (issue #25)."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    before = hass.states.get(temp).state
    shadows[MAC] = ResideoConnectionError("timed out")

    await mock_api.streams[0].on_connected()
    await clock.advance(61)

    assert init_integration.runtime_data.last_update_success
    assert hass.states.get(temp).state == before

    device_shadow["Reported"]["DisplayedIndoorTemperature"] = 68.0
    shadows[MAC] = device_shadow
    await clock.advance(4)
    assert hass.states.get(temp).state == "68.0"


async def test_a_second_failed_resync_after_a_reconnect_is_reported(
    hass: HomeAssistant, init_integration, mock_api, shadows, clock
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    shadows[MAC] = ResideoConnectionError("api down")

    await mock_api.streams[0].on_connected()
    await clock.advance(61)
    await clock.advance(4)

    coordinator = init_integration.runtime_data
    assert not coordinator.last_update_success
    assert hass.states.get(temp).state == "unavailable"
    assert str(coordinator.last_exception) == "thermostat 1: api down"


async def test_a_503_on_a_resync_after_a_reconnect_is_reported_at_once(
    hass: HomeAssistant, init_integration, mock_api, shadows, clock
) -> None:
    shadows[MAC] = ResideoUnavailableError("GET .../x -> 503", service_message=None)

    await mock_api.streams[0].on_connected()
    await clock.advance(61)

    assert not init_integration.runtime_data.last_update_success
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"{CLOUD_UNAVAILABLE_ISSUE}_{init_integration.entry_id}"
    )


async def test_a_rejected_token_on_a_resync_after_a_reconnect_starts_reauth(
    hass: HomeAssistant, init_integration, mock_api, shadows, clock
) -> None:
    shadows[MAC] = ResideoAuthError("token revoked")

    await mock_api.streams[0].on_connected()
    await clock.advance(61)

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(flow["context"]["source"] == "reauth" for flow in flows)


async def test_locations_reconnecting_together_share_one_resync(
    hass: HomeAssistant, two_locations, mock_api, clock
) -> None:
    """Setup connects both streams, and neither that nor a stall reads the account per stream."""
    mock_api.async_get_device.reset_mock()
    for stream in mock_api.streams:
        await stream.on_connected()
    await clock.advance(1)
    mock_api.async_get_device.assert_not_awaited()

    await clock.advance(60)
    assert _reads(mock_api) == [MAC, MAC2]


async def test_a_reconnect_reads_its_own_location_and_not_again_for_a_while(
    hass: HomeAssistant, two_locations, mock_api, clock
) -> None:
    mock_api.async_get_device.reset_mock()
    await mock_api.streams[1].on_connected()
    await clock.advance(61)
    assert _reads(mock_api) == [MAC2]

    await mock_api.streams[1].on_connected()
    await clock.advance(61)
    assert _reads(mock_api) == [MAC2]  # five minutes have not passed
    await clock.advance(301)
    assert _reads(mock_api) == [MAC2, MAC2]


async def test_a_reconnect_after_an_outage_is_read_right_away(
    hass: HomeAssistant, init_integration, mock_api, clock
) -> None:
    """With the entities unavailable there is no state to keep showing until a later read."""
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    stream = mock_api.streams[0]
    await stream.on_connected()
    await clock.advance(61)  # a recent resync must not hold this one back either
    stream.on_error(ResideoConnectionError("socket dropped"))
    await hass.async_block_till_done()
    assert hass.states.get(temp).state == "unavailable"

    await stream.on_connected()
    await clock.advance(0.1)

    assert hass.states.get(temp).state == "76.0"


async def test_a_rate_limit_ends_the_resync_and_the_rest_is_read_later(
    hass: HomeAssistant, two_locations, mock_api, shadows, device_shadow, clock
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    shadows[MAC] = RATE_LIMITED
    mock_api.async_get_device.reset_mock()
    for stream in mock_api.streams:
        await stream.on_connected()
    await clock.advance(61)
    assert _reads(mock_api) == [MAC]  # the second thermostat is not pushed into the same limit
    assert hass.states.get(temp).state == "76.0"

    await clock.advance(61)  # refused again, so the wait doubles
    assert _reads(mock_api) == [MAC, MAC]
    shadows[MAC] = device_shadow
    await clock.advance(61)
    assert _reads(mock_api) == [MAC, MAC]
    await clock.advance(121)
    assert _reads(mock_api) == [MAC, MAC, MAC, MAC2]


async def test_a_rate_limit_on_a_re_read_after_a_command_keeps_the_state(
    hass: HomeAssistant, two_locations, mock_api, shadows, device_shadow, clock
) -> None:
    temp = eid(hass, "sensor", f"{MAC}_indoor_temperature")
    coordinator = two_locations.runtime_data
    shadows[MAC] = RATE_LIMITED
    mock_api.async_get_device.reset_mock()

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _reads(mock_api) == [MAC]
    assert coordinator.last_update_success
    assert hass.states.get(temp).state == "76.0"

    device_shadow["Reported"]["DisplayedIndoorTemperature"] = 68.0
    shadows[MAC] = device_shadow
    await clock.advance(61)
    assert _reads(mock_api) == [MAC, MAC, MAC2]
    assert hass.states.get(temp).state == "68.0"


@pytest.mark.parametrize(
    "read", ["async_get_rooms", "async_get_configuration", "async_get_priority"]
)
async def test_a_rate_limit_on_a_best_effort_read_keeps_what_was_read_before(
    hass: HomeAssistant, init_integration, mock_api, read: str
) -> None:
    coordinator = init_integration.runtime_data
    before = coordinator.data[MAC]
    getattr(mock_api, read).side_effect = RATE_LIMITED

    await coordinator.async_refresh()

    assert coordinator.data[MAC] == before


async def test_a_push_during_a_read_is_not_undone_by_the_snapshot(
    hass: HomeAssistant, init_integration, mock_api, device_shadow, clock
) -> None:
    """The snapshot brings what is never pushed, and the push what is newer than the snapshot."""
    coordinator = init_integration.runtime_data
    device_shadow["Reported"]["ScheduleEnabled"] = True
    rooms = mock_api.async_get_rooms.side_effect

    def _push_meanwhile(mac: str):
        mock_api.streams[0].on_event(_live("DisplayedIndoorTemperature", {"Value": 79.0}))
        return rooms(mac)

    mock_api.async_get_rooms.side_effect = _push_meanwhile
    assert not coordinator.data[MAC].thermostat.attributes["Reported"]["ScheduleEnabled"]

    await coordinator.async_refresh()
    reported = coordinator.data[MAC].thermostat.attributes["Reported"]
    assert reported["DisplayedIndoorTemperature"] == 79.0
    assert reported["ScheduleEnabled"]

    device_shadow["Reported"]["ScheduleEnabled"] = False
    await mock_api.streams[0].on_connected()
    await clock.advance(61)
    reported = coordinator.data[MAC].thermostat.attributes["Reported"]
    assert reported["DisplayedIndoorTemperature"] == 79.0
    assert not reported["ScheduleEnabled"]


async def test_unloading_cancels_a_resync_that_is_due(
    hass: HomeAssistant, init_integration, mock_api, clock
) -> None:
    await mock_api.streams[0].on_connected()
    mock_api.async_get_device.reset_mock()
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    await clock.advance(61)
    mock_api.async_get_device.assert_not_awaited()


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
