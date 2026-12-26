"""The app's Display settings: brightness and the idle screen, each block written whole."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.resideo.const import DOMAIN
from tests.homes import load_home

from .conftest import eid, home_api, setup_integration

HOME = "elitepro-s1200-redlink"


@pytest.fixture
async def api(hass: HomeAssistant, mock_config_entry):
    """Two ElitePROs on auto-brightness at the Normal offset, idle screen on Style 1."""
    api = home_api(load_home(HOME))
    await setup_integration(hass, mock_config_entry, api)
    return api


def _idle_screen(index: int = 0) -> dict:
    reported = load_home(HOME)["data"]["devices"][index]["configuration"]["Reported"]
    return reported["DisplayConfiguration"]["IdleScreenConfiguration"]


async def _call(hass: HomeAssistant, platform: str, service: str, key: str, mac: str, **data) -> None:
    entity_id = eid(hass, platform, f"{mac}_{key}")
    await hass.services.async_call(
        platform, service, {"entity_id": entity_id, **data}, blocking=True
    )


def _state(hass: HomeAssistant, platform: str, key: str, mac: str) -> str:
    return hass.states.get(eid(hass, platform, f"{mac}_{key}")).state


async def test_display_settings_are_shown_by_the_apps_names(hass: HomeAssistant, api) -> None:
    mac = api.macs[0]

    # A control whose name is filed under the wrong platform comes up with the device's name.
    for platform, key, name in (
        ("switch", "auto_brightness", "Auto-brightness"),
        ("switch", "idle_screen_motion_trigger", "Idle screen wakes on motion"),
        ("select", "auto_brightness_offset", "Auto-brightness offset"),
        ("select", "idle_screen_style", "Idle screen style"),
        ("select", "idle_screen_color", "Idle screen color"),
        ("select", "idle_screen_contrast", "Idle screen contrast"),
        ("number", "active_brightness", "Active brightness"),
        ("number", "inactive_brightness", "Inactive brightness"),
    ):
        state = hass.states.get(eid(hass, platform, f"{mac}_{key}"))
        assert state.attributes["friendly_name"].endswith(name)

    assert _state(hass, "switch", "auto_brightness", mac) == "on"
    assert _state(hass, "switch", "idle_screen_motion_trigger", mac) == "on"
    assert _state(hass, "select", "auto_brightness_offset", mac) == "normal"
    assert _state(hass, "select", "idle_screen_style", mac) == "style_1"
    # The two levels take the offset's place while auto-brightness is off, as in the app.
    assert _state(hass, "number", "active_brightness", mac) == "unavailable"
    assert _state(hass, "number", "inactive_brightness", mac) == "unavailable"


async def test_the_color_and_its_contrast_are_read_from_one_number(hass: HomeAssistant, api) -> None:
    assert _idle_screen()["CurrentColorSetting"] == 11
    mac = api.macs[0]
    assert _state(hass, "select", "idle_screen_color", mac) == "grey"
    assert _state(hass, "select", "idle_screen_contrast", mac) == "on_white"
    color = hass.states.get(eid(hass, "select", f"{mac}_idle_screen_color"))
    assert color.attributes["options"] == ["grey", "rust", "gold", "green", "teal", "blue", "purple"]


async def test_the_styles_are_not_numbered_from_style_1(hass: HomeAssistant, api) -> None:
    mac = api.macs[0]

    await _call(hass, "select", "select_option", "idle_screen_style", mac, option="style_7")

    api.async_set_display_configuration.assert_awaited_once_with(
        mac, {**_idle_screen(), "CurrentSetting": 0}
    )


async def test_the_motion_switch_sends_the_idle_screen_whole(hass: HomeAssistant, api) -> None:
    mac = api.macs[0]

    await _call(hass, "switch", "turn_off", "idle_screen_motion_trigger", mac)

    api.async_set_display_configuration.assert_awaited_once_with(
        mac, {**_idle_screen(), "MotionTriggerToHomeScreen": False}
    )
    assert _state(hass, "switch", "idle_screen_motion_trigger", mac) == "off"


async def test_a_second_idle_screen_write_keeps_the_first(hass: HomeAssistant, api) -> None:
    """The snapshot lags a write, so the second body is composed from what is in flight."""
    mac = api.macs[0]

    await _call(hass, "select", "select_option", "idle_screen_style", mac, option="style_3")
    await _call(hass, "switch", "turn_off", "idle_screen_motion_trigger", mac)

    assert api.async_set_display_configuration.await_args.args == (
        mac,
        {**_idle_screen(), "CurrentSetting": 4, "MotionTriggerToHomeScreen": False},
    )


async def test_style_6_takes_a_background_with_it(hass: HomeAssistant, api) -> None:
    mac = api.macs[0]

    await _call(hass, "select", "select_option", "idle_screen_style", mac, option="style_6")

    api.async_set_display_configuration.assert_awaited_once_with(
        mac, {**_idle_screen(), "CurrentSetting": 7, "CurrentColorSetting": 22}
    )
    assert _state(hass, "select", "idle_screen_color", mac) == "unavailable"
    contrast = hass.states.get(eid(hass, "select", f"{mac}_idle_screen_contrast"))
    assert contrast.state == "black"
    assert contrast.attributes["options"] == ["black", "white"]


async def test_a_color_keeps_the_contrast_and_a_contrast_keeps_the_color(
    hass: HomeAssistant, api
) -> None:
    """Grey on white is 11; green on white is 8, and green tinted 9."""
    mac = api.macs[0]

    await _call(hass, "select", "select_option", "idle_screen_color", mac, option="green")
    assert api.async_set_display_configuration.await_args.args == (
        mac, {**_idle_screen(), "CurrentColorSetting": 8}
    )
    await _call(hass, "select", "select_option", "idle_screen_contrast", mac, option="tinted")
    assert api.async_set_display_configuration.await_args.args == (
        mac, {**_idle_screen(), "CurrentColorSetting": 9}
    )

    assert _state(hass, "select", "idle_screen_color", mac) == "green"
    assert _state(hass, "select", "idle_screen_contrast", mac) == "tinted"


async def test_the_offset_is_sent_with_the_rest_of_the_backlight(hass: HomeAssistant, api) -> None:
    mac = api.macs[0]

    await _call(hass, "select", "select_option", "auto_brightness_offset", mac, option="dimmer")

    api.async_set_backlight_configuration.assert_awaited_once_with(
        mac, active=10, inactive=10, auto=True, remote_change_indication=True, auto_level=2
    )


async def test_auto_brightness_off_swaps_the_offset_for_the_two_levels(
    hass: HomeAssistant, api
) -> None:
    mac = api.macs[0]

    await _call(hass, "switch", "turn_off", "auto_brightness", mac)

    api.async_set_backlight_configuration.assert_awaited_once_with(
        mac, active=10, inactive=10, auto=False, remote_change_indication=True, auto_level=None
    )
    assert _state(hass, "select", "auto_brightness_offset", mac) == "unavailable"
    assert _state(hass, "number", "active_brightness", mac) == "10"
    assert _state(hass, "number", "inactive_brightness", mac) == "10"


async def test_active_brightness_takes_inactive_down_with_it(hass: HomeAssistant, api) -> None:
    mac = api.macs[0]
    await _call(hass, "switch", "turn_off", "auto_brightness", mac)

    await _call(hass, "number", "set_value", "active_brightness", mac, value=4)

    sent = api.async_set_backlight_configuration.await_args.kwargs
    assert (sent["active"], sent["inactive"], sent["auto"]) == (4, 4, False)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "number", "set_value", "inactive_brightness", mac, value=6)


async def test_leaving_style_6_takes_the_apps_default_color(
    hass: HomeAssistant, mock_config_entry
) -> None:
    api = home_api(load_home("s1000-eim-sc5-alarms"))
    await setup_integration(hass, mock_config_entry, api)
    registry = er.async_get(hass)
    (mac,) = (
        mac
        for mac in api.macs
        if registry.async_get_entity_id("select", DOMAIN, f"{mac}_idle_screen_style")
    )

    await _call(hass, "select", "select_option", "idle_screen_style", mac, option="style_1")

    sent = api.async_set_display_configuration.await_args.args[1]
    assert (sent["CurrentSetting"], sent["CurrentColorSetting"]) == (2, 9)
    assert _state(hass, "select", "idle_screen_color", mac) == "green"
    assert _state(hass, "select", "idle_screen_contrast", mac) == "tinted"


async def test_a_thermostat_on_style_6_is_offered_backgrounds(
    hass: HomeAssistant, mock_config_entry
) -> None:
    api = home_api(load_home("s1000-eim-sc5-alarms"))
    await setup_integration(hass, mock_config_entry, api)
    registry = er.async_get(hass)
    # One thermostat in this home reports a DisplayConfiguration.
    (mac,) = (
        mac
        for mac in api.macs
        if registry.async_get_entity_id("select", DOMAIN, f"{mac}_idle_screen_style")
    )

    assert _state(hass, "select", "idle_screen_style", mac) == "style_6"
    assert _state(hass, "select", "idle_screen_color", mac) == "unavailable"
    contrast = hass.states.get(eid(hass, "select", f"{mac}_idle_screen_contrast"))
    assert contrast.state == "black"
    assert contrast.attributes["options"] == ["black", "white"]

    await _call(hass, "select", "select_option", "idle_screen_contrast", mac, option="white")
    assert api.async_set_display_configuration.await_args.args[1]["CurrentColorSetting"] == 23


async def test_a_jasper_t5_gets_no_display_controls(hass: HomeAssistant, mock_config_entry) -> None:
    """It reports no DisplayConfiguration and, of the backlight, only the inactive level."""
    api = home_api(load_home("jasper-t5-x2"))
    await setup_integration(hass, mock_config_entry, api)

    registry = er.async_get(hass)
    for mac in api.macs:
        assert registry.async_get_entity_id("switch", DOMAIN, f"{mac}_feels_like")
        for platform, key in (
            ("switch", "auto_brightness"),
            ("switch", "idle_screen_motion_trigger"),
            ("select", "auto_brightness_offset"),
            ("select", "idle_screen_style"),
            ("select", "idle_screen_color"),
            ("select", "idle_screen_contrast"),
            ("number", "active_brightness"),
            ("number", "inactive_brightness"),
        ):
            assert not registry.async_get_entity_id(platform, DOMAIN, f"{mac}_{key}")
