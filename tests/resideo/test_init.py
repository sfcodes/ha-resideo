"""Setup / unload / device-removal tests."""

from __future__ import annotations

import re

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.resideo import async_remove_config_entry_device
from custom_components.resideo.aioresideo.exceptions import (
    EDGE_MESSAGE_MAX,
    ResideoAuthError,
    ResideoConnectionError,
    ResideoUnavailableError,
    edge_message,
)
from custom_components.resideo.availability import async_report_unavailable
from custom_components.resideo.const import (
    CLOUD_UNAVAILABLE_ISSUE,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from tests.homes import load_home

from .conftest import MAC, FakeStream, eid, home_api, setup_integration

# Verbatim from api.resideo.com, which has answered every consumer call with this since
# Resideo retired that host in Sept 2026.
RESIDEO_SAYS = "The API is temporarily down for planned maintenance. Please try again later."


def _refusing_cloud() -> ResideoUnavailableError:
    return ResideoUnavailableError(
        "GET https://api.ha.resideo.com/ris-public-api/api/v1/accounts -> 503",
        service_message=RESIDEO_SAYS,
    )


def _issue(hass: HomeAssistant, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{CLOUD_UNAVAILABLE_ISSUE}_{entry.entry_id}"
    )


async def test_setup_and_unload(hass: HomeAssistant, init_integration, mock_api) -> None:
    entry = init_integration
    assert entry.state is ConfigEntryState.LOADED

    # One stream per location, connected during setup.
    assert len(mock_api.streams) == 1
    stream = mock_api.streams[0]
    assert stream.connected
    assert stream.device_ids == [MAC]  # the smoke detector was filtered out

    # A representative entity per platform exists and has state.
    assert hass.states.get(eid(hass, "climate", f"{MAC}_climate"))
    assert hass.states.get(eid(hass, "sensor", f"{MAC}_indoor_temperature"))
    assert hass.states.get(eid(hass, "binary_sensor", f"{MAC}_online"))
    assert hass.states.get(eid(hass, "switch", f"{MAC}_feels_like"))

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert stream.stopped


async def test_setup_takes_the_email_out_of_an_older_title(
    hass: HomeAssistant, init_integration
) -> None:
    """Up to 0.6.1 an e-mail and password sign-in titled the entry with the address."""
    assert init_integration.title == "Resideo"


async def test_setup_keeps_a_title_the_owner_typed(hass: HomeAssistant, mock_api) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Lake house (Resideo)", data={CONF_REFRESH_TOKEN: "refresh-token"}
    )
    await setup_integration(hass, entry, mock_api)
    assert entry.title == "Lake house (Resideo)"


async def test_discovery_auth_failure_starts_reauth(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    mock_api.async_get_accounts.side_effect = ResideoAuthError("token revoked")
    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(flow["context"]["source"] == "reauth" for flow in flows)


async def test_no_supported_thermostats_fails_setup_listing_devices(
    hass: HomeAssistant, mock_config_entry, mock_api, accounts_data
) -> None:
    """An account with devices but no thermostats fails permanently, naming what it found."""
    location = accounts_data["data"]["consumerUsers"][0]["consumerAccount"]["locations"][0]
    location["consumerDevices"] = [
        cd
        for cd in location["consumerDevices"]
        if cd["device"]["globalDeviceType"] != "Denali_S1200"
    ]
    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    assert "No supported thermostats" in mock_config_entry.reason
    assert "OneLink_SC (SmokeDetectorDevice)" in mock_config_entry.reason


async def test_smoke_alarms_are_not_set_up_as_thermostats(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The cloud files an SC5 alarm under a thermostat's kind; its product family tells them apart."""
    home = load_home("s1000-eim-sc5-alarms")
    in_account = [(d["model"], d["kind"]) for d in home["data"]["account_devices"]]
    assert in_account == [("Citadel_SC5", "LyricThermostatDevice")] * 3 + [
        ("Denali_S1000", "LyricThermostatDevice")
    ]
    api = home_api(home)

    await setup_integration(hass, mock_config_entry, api)

    (mac,) = api.macs
    assert hass.states.async_entity_ids("climate") == [eid(hass, "climate", f"{mac}_climate")]
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), mock_config_entry.entry_id)
    assert len([d for d in devices if d.via_device_id is None]) == 1
    # Nothing is read for an alarm: each read was four requests that came back empty.
    assert {call.args[0] for call in api.async_get_device.call_args_list} == {mac}


async def test_leak_detectors_are_not_set_up_as_thermostats(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The cloud files an L1 leak detector under a thermostat's kind too; its family is its own."""
    home = load_home("elitepro-s1100-eim-l1-leak-sc5")
    in_account = [(d["model"], d["kind"]) for d in home["data"]["account_devices"]]
    assert in_account == [
        ("LeakDetector_L1_T", "LyricThermostatDevice"),
        ("LeakDetector_L1_R", "LyricThermostatDevice"),
        ("Denali_S1100", "LyricThermostatDevice"),
        ("Citadel_SC5", "LyricThermostatDevice"),
    ]
    api = home_api(home)

    await setup_integration(hass, mock_config_entry, api)

    (mac,) = api.macs
    assert hass.states.async_entity_ids("climate") == [eid(hass, "climate", f"{mac}_climate")]
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), mock_config_entry.entry_id)
    assert len([d for d in devices if d.via_device_id is None]) == 1
    assert {call.args[0] for call in api.async_get_device.call_args_list} == {mac}


async def test_empty_account_fails_setup_with_platform_hint(
    hass: HomeAssistant, mock_config_entry, mock_api, accounts_data
) -> None:
    """An account with no devices at all fails permanently with the platform hint."""
    location = accounts_data["data"]["consumerUsers"][0]["consumerAccount"]["locations"][0]
    location["consumerDevices"] = []
    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    assert "No devices found" in mock_config_entry.reason
    assert "separate Resideo system" in mock_config_entry.reason


@pytest.mark.parametrize(
    "error", [ResideoConnectionError("negotiate failed"), ValueError("nobody expected this")]
)
async def test_stream_connect_failure_retries_setup(
    hass: HomeAssistant, mock_config_entry, mock_api, monkeypatch, error: Exception
) -> None:
    async def _fail(self, timeout: float = 30.0) -> None:
        raise error

    monkeypatch.setattr(FakeStream, "async_connect_once_or_raise", _fail)
    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    # The failed streams were torn down rather than leaked.
    assert all(stream.stopped for stream in mock_api.streams)


async def test_refused_cloud_retries_setup_and_raises_a_repair(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """A 503 at discovery: retry (not a permanent failure), tell the user what Resideo said,
    and raise the repair card that explains how to tell an outage from a retired endpoint."""
    mock_api.async_get_accounts.side_effect = _refusing_cloud()
    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    # HA raises ConfigEntryNotReady bare from the first refresh, which would leave the card
    # blank; the integration re-raises it with the coordinator's message.
    assert mock_config_entry.reason is not None
    assert RESIDEO_SAYS in mock_config_entry.reason

    issue = _issue(hass, mock_config_entry)
    assert issue is not None
    assert issue.translation_key == CLOUD_UNAVAILABLE_ISSUE
    # The card is rendered as Markdown, where a backslash before a mark shows the mark alone.
    assert issue.translation_placeholders["message"] == RESIDEO_SAYS.replace(".", "\\.")


async def test_the_repair_shows_resideos_words_as_text_not_as_markdown(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The message comes from a server. It must not be able to put a heading or a link on a
    card that reads as this integration's advice."""
    mock_config_entry.add_to_hass(hass)
    body = {
        "statusCode": 503,
        "message": "maintenance\n\n## Action required\n[Sign in again](https://example.com/login)",
    }
    err = ResideoUnavailableError("GET ... -> 503", service_message=edge_message(body))

    async_report_unavailable(hass, mock_config_entry, err)

    shown = _issue(hass, mock_config_entry).translation_placeholders["message"]
    assert "\n" not in shown
    assert shown == (
        "maintenance \\#\\# Action required "
        "\\[Sign in again\\]\\(https\\:\\/\\/example\\.com\\/login\\)"
    )


def test_an_edge_message_is_cut_to_a_bounded_length() -> None:
    message = edge_message({"statusCode": 503, "message": "x" * 5000})
    assert message is not None
    assert len(message) == EDGE_MESSAGE_MAX


def test_refusal_message_never_promises_recovery() -> None:
    """The regression this feature exists to fix.

    The first version of this told users "Home Assistant will keep retrying automatically" and
    "this issue clears itself once the API is back". Both were false — Resideo had retired the
    host, not taken it down — and that reassurance is precisely what stopped anyone looking
    further for a day and a half.

    The one-line reason states what happened and quotes Resideo; it must claim nothing about
    what happens next. (The repair description *may* say things will recover, but only inside
    the branch where the user has confirmed the phone app is broken too.)
    """
    from custom_components.resideo.availability import unavailable_reason

    reason = unavailable_reason(_refusing_cloud())
    assert RESIDEO_SAYS in reason  # Resideo's own words, verbatim
    ours = reason.replace(RESIDEO_SAYS, "").lower()  # ...and nothing of ours around them
    for promise in ("retry", "retrying", "automatically", "comes back", "clears itself"):
        assert promise not in ours


async def test_repair_text_resolves_and_sends_the_user_to_the_phone_app(
    hass: HomeAssistant, init_integration, mock_config_entry
) -> None:
    """Goes through HA's own translation loader, so it also pins the wiring.

    Home Assistant reads `translations/en.json`, never `strings.json` (hassfest validates the
    latter), so a block spliced into only one of them renders as a raw key in the UI with every
    unit test still green. And the copy itself carries the discriminator: nothing in a 503 tells
    "Resideo is down" apart from "Resideo stopped serving this address", but the Resideo Connect
    app does, instantly. If that instruction is ever edited out, the card is unactionable again.
    """
    from homeassistant.helpers import translation

    strings = await translation.async_get_translations(hass, "en", "issues", {DOMAIN})
    prefix = f"component.{DOMAIN}.issues.{CLOUD_UNAVAILABLE_ISSUE}"
    assert strings[f"{prefix}.title"]
    description = strings[f"{prefix}.description"]

    assert "Resideo Connect app" in description
    # Both halves of the fork, or the user can't act on the answer either way.
    assert "app is failing too" in description
    assert "app still works normally" in description

    # Every placeholder the text asks for is actually supplied at create time.
    from custom_components.resideo.availability import async_report_unavailable

    async_report_unavailable(hass, mock_config_entry, _refusing_cloud())
    supplied = _issue(hass, mock_config_entry).translation_placeholders
    assert set(re.findall(r"{(\w+)}", description)) == set(supplied)
    description.format(**supplied)  # raises if a placeholder is missing or misspelled


async def test_repair_keeps_its_original_start_time_across_failures(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """Re-reporting must not restart the clock: how long this has lasted is half of what
    tells a real outage apart from a retired endpoint."""
    from custom_components.resideo.availability import async_report_unavailable

    mock_config_entry.add_to_hass(hass)
    async_report_unavailable(hass, mock_config_entry, _refusing_cloud())
    first = _issue(hass, mock_config_entry)
    assert first is not None
    created, since = first.created, first.translation_placeholders["since"]

    async_report_unavailable(hass, mock_config_entry, _refusing_cloud())
    again = _issue(hass, mock_config_entry)
    assert again.created == created
    assert again.translation_placeholders["since"] == since


async def test_recovery_clears_the_repair(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """Once anything gets through, the card goes away on its own."""
    serving_accounts = mock_api.async_get_accounts.side_effect  # conftest's fixture-backed lambda
    mock_api.async_get_accounts.side_effect = _refusing_cloud()
    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        assert _issue(hass, mock_config_entry) is not None

        mock_api.async_get_accounts.side_effect = serving_accounts
        await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _issue(hass, mock_config_entry) is None


async def test_unload_leaves_the_repair_standing(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """Unload must not clear it: a reload runs through unload, and deleting the issue would
    reset both the user's dismissal and the start time. Removing the entry does clear it."""
    from custom_components.resideo.availability import async_report_unavailable

    mock_config_entry.add_to_hass(hass)
    from unittest.mock import patch

    with patch("custom_components.resideo.Resideo", return_value=mock_api):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        async_report_unavailable(hass, mock_config_entry, _refusing_cloud())

        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert _issue(hass, mock_config_entry) is not None

    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, mock_config_entry) is None


def _devices(hass: HomeAssistant, entry) -> tuple[dr.DeviceEntry, list[dr.DeviceEntry]]:
    """The entry's thermostat device, and its other devices (the remote room sensors)."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    thermostat = next(d for d in devices if (DOMAIN, MAC) in d.identifiers)
    return thermostat, [d for d in devices if d is not thermostat]


async def test_room_sensors_are_linked_to_their_thermostat(
    hass: HomeAssistant, mock_config_entry, mock_api, caplog
) -> None:
    """A remote room sensor is a sub-device of its thermostat, linked by registry id."""
    await setup_integration(hass, mock_config_entry, mock_api)

    thermostat, room_sensors = _devices(hass, mock_config_entry)
    assert room_sensors
    assert all(d.via_device_id == thermostat.id for d in room_sensors)
    # Home Assistant reports a deprecated registry call (``via_device`` since 2026.9)
    # through this logger, naming the integration.
    assert not [r for r in caplog.records if r.name == "homeassistant.helpers.frame"]


async def test_room_sensor_link_does_not_depend_on_platform_order(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """The thermostat is registered before any platform, so a platform that only has
    room-sensor entities (``select``) can still link them when it is set up first."""
    from unittest.mock import patch

    with patch("custom_components.resideo.PLATFORMS", [Platform.SELECT]):
        await setup_integration(hass, mock_config_entry, mock_api)

        thermostat, room_sensors = _devices(hass, mock_config_entry)
        assert room_sensors
        assert all(d.via_device_id == thermostat.id for d in room_sensors)
        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def test_remove_config_entry_device(hass: HomeAssistant, init_integration) -> None:
    entry = init_integration
    registry = dr.async_get(hass)

    live, _ = _devices(hass, entry)
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "REMOVED_SENSOR")}
    )

    assert await async_remove_config_entry_device(hass, entry, live) is False
    assert await async_remove_config_entry_device(hass, entry, stale) is True


async def test_token_rotation_persisted(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """The token_updated callback writes a rotated refresh token back into the entry."""
    captured: dict = {}

    from unittest.mock import patch

    def _capture_resideo(session, *, refresh_token, token_updated_cb, **kwargs):
        captured["cb"] = token_updated_cb
        return mock_api

    with patch("custom_components.resideo.Resideo", side_effect=_capture_resideo):
        mock_config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

        captured["cb"]({"refresh_token": "rotated", "access_token": "x", "expires_at": 1234.5})
        await hass.async_block_till_done()

    assert mock_config_entry.data["refresh_token"] == "rotated"
    assert mock_config_entry.data["access_token"] == "x"
    assert mock_config_entry.data["expires_at"] == 1234.5


async def test_setup_reuses_the_stored_access_token(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    """A restart within the token's lifetime must not spend a refresh (Auth0 rate-limits them)."""
    captured: dict = {}

    from unittest.mock import patch

    def _capture_resideo(session, **kwargs):
        captured.update(kwargs)
        return mock_api

    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, "access_token": "stored", "expires_at": 1234.5},
    )
    with patch("custom_components.resideo.Resideo", side_effect=_capture_resideo):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert captured["access_token"] == "stored"
    assert captured["expires_at"] == 1234.5
