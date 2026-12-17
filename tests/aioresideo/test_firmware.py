"""Firmware lookup on devices with and without a firmware package."""

from custom_components.resideo.aioresideo import ResideoThermostat
from tests.homes import load_home


def _thermostat() -> ResideoThermostat:
    return ResideoThermostat(load_home("elitepro-s1200-redlink")["data"]["devices"][0]["shadow"])


def test_firmware_uses_thermostat_revision_without_packages() -> None:
    device = _thermostat()
    del device.reported["FirmwareSystem"], device.reported["FirmwareUpdate"]
    device.zone_accessories.reverse()
    assert device.firmware_version == "01.3607.730"


def test_firmware_never_borrows_a_remote_sensor_revision() -> None:
    device = _thermostat()
    del device.reported["FirmwareSystem"], device.reported["FirmwareUpdate"]
    device.zone_accessories.pop(0)
    assert device.firmware_version is None


def test_firmware_keeps_package_precedence() -> None:
    device = _thermostat()
    device.reported["FirmwareSystem"]["SwPackage"] = "primary"
    device.reported["FirmwareUpdate"]["SwPackage"] = "secondary"
    assert device.firmware_version == "primary"
    del device.reported["FirmwareSystem"]
    assert device.firmware_version == "secondary"
