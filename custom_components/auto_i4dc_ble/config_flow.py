"""Configure beacon identities privately, without contacting Bluetooth devices."""
from __future__ import annotations

from typing import Any
import probatio
from homeassistant import config_entries
from homeassistant.core import callback

from .const import CONF_ADVANCED_LOGGING, CONF_TIMEOUT, DEFAULT_TIMEOUT, DOMAIN, NAME
from .settings import FIELDS, normalize_address, read_settings


def _schema(values=None, *, include_address=True, include_logging=False):
    values = values or {}
    schema = {}
    for key in FIELDS:
        if key == "address" and not include_address:
            continue
        marker = probatio.Required(key, **({"default": values[key]} if key in values else {}))
        schema[marker] = (probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=65535))
                          if key.endswith(("_major", "_minor")) else str)
    schema[probatio.Required(CONF_TIMEOUT, default=values.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))] = probatio.All(probatio.Coerce(int), probatio.Range(min=10, max=30))
    if include_logging:
        schema[probatio.Required(CONF_ADVANCED_LOGGING, default=values.get(CONF_ADVANCED_LOGGING, False))] = bool
    return probatio.Schema(schema)


def _validated(data):
    address, _ = read_settings(data)
    return {**data, "address": address}


class AutoI4DCBLEConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2
    MINOR_VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors = {}
        if user_input is not None:
            try:
                data = _validated(user_input)
            except ValueError:
                errors["base"] = "invalid_configuration"
            else:
                await self.async_set_unique_id(data["address"].lower())
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=NAME, data=data)
        return self.async_show_form(step_id="user", data_schema=_schema(user_input), errors=errors)

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        values = {**entry.data, **entry.options}
        if "address" not in values and entry.unique_id:
            values["address"] = entry.unique_id
        errors = {}
        if user_input is not None:
            try:
                data = _validated(user_input)
            except ValueError:
                errors["base"] = "invalid_configuration"
            else:
                await self.async_set_unique_id(data["address"].lower())
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry, data_updates=data,
                    options={CONF_ADVANCED_LOGGING: values.get(CONF_ADVANCED_LOGGING, False)},
                )
        return self.async_show_form(step_id="reconfigure", data_schema=_schema(user_input or values), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return AutoI4DCBLEOptionsFlow()


class AutoI4DCBLEOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        values = {**entry.data, **entry.options}
        errors = {}
        if user_input is not None:
            try:
                read_settings({**values, **user_input})
            except ValueError:
                errors["base"] = "invalid_configuration"
            else:
                return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(step_id="init", data_schema=_schema(user_input or values, include_address=False, include_logging=True), errors=errors)
