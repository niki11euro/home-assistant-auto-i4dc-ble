"""Two independent scanner trackers; never control the garage door."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import BaseScannerEntity, SourceType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, NAME
from .coordinator import AutoI4DCBLECoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(AutoI4DCBLETracker(coordinator, key) for key in coordinator.policy.identities)


class AutoI4DCBLETracker(BaseScannerEntity):
    """A complete iBeacon identity, not the shared transmitter MAC."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_source_type = SourceType.BLUETOOTH_LE
    _attr_entity_registry_enabled_default = True

    def __init__(self, coordinator: AutoI4DCBLECoordinator, key: str) -> None:
        self.coordinator = coordinator
        self.key = key
        self.entity_id = f"device_tracker.{DOMAIN}_{key}"
        self._attr_unique_id = f"{coordinator.policy.address.lower()}_{key}"
        self._attr_translation_key = key
        self._attr_name = "Auto" if key == "auto" else "Kombi"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.policy.address)}, name=NAME, model="Dual iBeacon"
        )

    @property
    def is_connected(self) -> bool | None:
        state = self.coordinator.policy.state(self.key)
        if state == "unknown":
            return None
        return state == "home"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Reception times/counters are available on demand in get_status. Keeping
        # them out of entity attributes prevents recorder writes on every packet.
        attributes = {"absence_timeout": self.coordinator.policy.timeout, "packet_evidence": "raw_only"}
        if self.coordinator.arrival_log.enabled:
            attributes["advanced_logging"] = True
            if arrival := self.coordinator.arrival_log.last(self.key):
                attributes.update({
                    "last_arrival_source": arrival["source"],
                    "last_arrival_scanner_name": arrival["scanner_name"],
                    "last_arrival_at": arrival["received_at"],
                    "last_arrival_rssi": arrival["rssi"],
                })
        return attributes

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self._async_changed))

    @callback
    def _async_changed(self) -> None:
        self.async_write_ha_state()
