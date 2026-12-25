"""Account-graph models (from GET /ris-public-api/api/v1/accounts)."""

from __future__ import annotations

import base64
from dataclasses import dataclass

from .base import ResideoBaseObject

# Product families the cloud files under a thermostat's kind that are not thermostats. One home
# (s1000-eim-sc5-alarms) has three SC5 smoke and CO alarms whose global id decodes to
# ``LyricThermostatDevice`` like the thermostat beside them; their shadow holds no zone and their
# configuration no system switch, so each came up as a thermostat with nothing in it. Another
# (elitepro-s1100-eim-l1-leak-sc5) has two L1 water leak detectors filed the same way, of the
# family ``LeakDetector``.
_NOT_A_THERMOSTAT = frozenset({"SmokeDetector", "LeakDetector"})


@dataclass(frozen=True)
class ResideoLocation:
    """One consumer location — the unit of SignalR subscription (spec §9.2).

    ``node_id`` is the location's raw base64 id (``ConsumerDeviceLocation:<uuid>``) — the exact
    argument ``SubscribeSignalRV2`` expects. ``device_ids`` are **all** device MACs at the
    location; the caller intersects with the devices it cares about.
    """

    node_id: str | None
    name: str | None
    device_ids: tuple[str, ...]


class ResideoAccountDevice(ResideoBaseObject):
    """A device flattened from the consumer account graph by ``ResideoClient.iter_devices``.

    - ``device_id`` / ``mac`` is the raw **MAC** (e.g. ``A0B1C2D3E4F5``) — what the thermostat
      device endpoints key on.
    - ``global_id`` is a base64 GraphQL global id of the form ``base64("<Type>:<id>")`` —
      e.g. decoding ``THlyaWNU…`` yields ``LyricThermostatDevice:A0B1C2D3E4F5``.
    - ``device_kind`` is that decoded ``<Type>`` and is the device-class signal;
      ``global_device_type`` is only a model name (e.g. ``Denali_S1200``) that does *not*
      contain "thermostat", so it can't be relied on alone.
    - ``product_family`` is what the product is sold as, and overrules the kind where the two
      disagree: an SC5 alarm is a ``LyricThermostatDevice`` of the family ``SmokeDetector``,
      an L1 leak detector one of the family ``LeakDetector``.
    """

    @property
    def name(self) -> str | None:
        return self.attributes.get("name")

    @property
    def location(self) -> str | None:
        return self.attributes.get("location")

    @property
    def device_id(self) -> str | None:
        return self.attributes.get("deviceId")

    # Alias — the thermostat endpoints call this the MAC.
    mac = device_id

    @property
    def global_device_type(self) -> str | None:
        """Model family, e.g. ``Denali_S1200`` (NOT a reliable device-class signal)."""
        return self.attributes.get("globalDeviceType")

    # Reads better at call sites (e.g. DeviceInfo.model).
    model = global_device_type

    @property
    def product_family(self) -> str | None:
        """``product.productFamily``: ``Thermostat`` on every thermostat captured so far."""
        return self.attributes.get("productFamily")

    @property
    def global_id(self) -> str | None:
        """The raw (base64) GraphQL global id."""
        return self.attributes.get("globalId") or self.attributes.get("id")

    @property
    def device_kind(self) -> str | None:
        """Decoded global-id ``<Type>``, e.g. ``LyricThermostatDevice`` (``None`` if undecodable)."""
        gid = self.global_id
        if not gid:
            return None
        try:
            decoded = base64.b64decode(gid + "=" * (-len(gid) % 4)).decode("utf-8", "ignore")
        except Exception:
            return None
        # decoded looks like "<Type>:<id>"
        return decoded.split(":", 1)[0] or None

    @property
    def is_thermostat(self) -> bool:
        if self.product_family in _NOT_A_THERMOSTAT:
            return False
        kind = (self.device_kind or "").lower()
        gdt = (self.global_device_type or "").lower()
        return "thermostat" in kind or "thermostat" in gdt or "lyric" in gdt
