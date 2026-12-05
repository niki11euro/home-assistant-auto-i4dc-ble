"""Redacted diagnostics; no raw packet bytes or beacon UUIDs are exported."""

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    return entry.runtime_data.async_status(redact=True)
