"""Config flow for Zendure Totals."""
from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback

from . import DOMAIN


class ZendureTotalsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Zendure Totals."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        from .cloud_options import ZendureTotalsOptionsFlow

        return ZendureTotalsOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Create Zendure Totals from the UI."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        if user_input is not None:
            return self.async_create_entry(title="Zendure Totals", data={})

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({}),
            description_placeholders={
                "source": "zendure_ha",
            },
        )

    async def async_step_import(self, import_config):
        """Create the single config entry from the temporary YAML bootstrap."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Zendure Totals", data={})
