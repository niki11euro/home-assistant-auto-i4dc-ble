"""Independent, raw-packet-only auto-i4dc BLE presence integration."""

from __future__ import annotations

from typing import Any

import probatio

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, SERVICE_GET_LOG, SERVICE_GET_STATUS
from .coordinator import AutoI4DCBLECoordinator

PLATFORMS = [Platform.DEVICE_TRACKER]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Share HA's receiver stream; do not start another Bluetooth scanner."""
    if not hasattr(bluetooth, "async_register_advertisement_callback"):
        raise ConfigEntryError("Auto i4dc BLE requires the Home Assistant 2026.11 Bluetooth API")
    try:
        coordinator = AutoI4DCBLECoordinator(hass, entry)
    except ValueError as exc:
        raise ConfigEntryError("Reconfigure Auto i4dc BLE: private Bluetooth and beacon parameters are missing or invalid") from exc
    entry.runtime_data = coordinator
    try:
        coordinator.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await coordinator.async_close()
        raise
    entries = hass.data.setdefault(DOMAIN, {})
    entries[entry.entry_id] = coordinator
    if not hass.services.has_service(DOMAIN, SERVICE_GET_STATUS):

        async def async_get_status(call: ServiceCall) -> dict[str, Any]:
            """Return observations without changing tracker or scanner state."""
            current = hass.data.get(DOMAIN, {})
            entry_id = call.data.get("config_entry_id")
            if entry_id is not None:
                if entry_id not in current:
                    raise ServiceValidationError("Unknown Auto i4dc BLE config entry")
                return current[entry_id].async_status()
            return {"entries": {key: value.async_status() for key, value in current.items()}}

        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_STATUS,
            async_get_status,
            schema=probatio.Schema({probatio.Optional("config_entry_id"): cv.string}),
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_GET_LOG):

        async def async_get_log(call: ServiceCall) -> dict[str, Any]:
            """Read recent optional debug events; never change reception or controls."""
            current = hass.data.get(DOMAIN, {})
            entry_id = call.data.get("config_entry_id")
            limit = call.data.get("limit", 100)
            if entry_id is not None:
                if entry_id not in current:
                    raise ServiceValidationError("Unknown Auto i4dc BLE config entry")
                return current[entry_id].async_log(limit=limit)
            return {"entries": {key: value.async_log(limit=limit) for key, value in current.items()}}

        hass.services.async_register(
            DOMAIN, SERVICE_GET_LOG, async_get_log,
            schema=probatio.Schema({
                probatio.Optional("config_entry_id"): cv.string,
                probatio.Optional("limit", default=100): probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=1000)),
            }),
            supports_response=SupportsResponse.ONLY,
        )
    entry.async_on_unload(entry.add_update_listener(_async_update_options))
    return True


async def _async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # A diagnostic toggle must not reset the presence baseline or subscriptions.
    if entry.runtime_data.async_apply_logging_options():
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Do not leave polling timers or packet subscriptions behind."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_close()
    entries = hass.data.get(DOMAIN, {})
    entries.pop(entry.entry_id, None)
    if not entries:
        hass.services.async_remove(DOMAIN, SERVICE_GET_STATUS)
        hass.services.async_remove(DOMAIN, SERVICE_GET_LOG)
        hass.data.pop(DOMAIN, None)
    return True


async def async_migrate_entry(hass, entry):
    """Use native entry migration; never publish or invent private identities."""
    from .migration import migrate_entry
    from .settings import MIGRATION_FIELDS, validated_data
    return await migrate_entry(hass, entry, domain=DOMAIN, fields=MIGRATION_FIELDS,
                               validator=validated_data, error_factory=ConfigEntryError)
