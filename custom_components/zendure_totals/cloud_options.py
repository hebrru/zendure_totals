"""Cloud options and explicitly requested HEMS account read-only probe."""
from homeassistant import config_entries

from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .cloud import CloudError, DISABLED, KEY, MANUAL, MODE, MODES
from .cloud_ha import check_cloud
from .hems_account import (
    ACCOUNT_ENABLED, ACCOUNT_REGION, ACCOUNT_USER, ACCOUNT_PASSWORD,
    ACCOUNT_FIELDS, REGIONS, AccountProvider, CONTROL_ENABLED,
)
from .hems_session import AuthorizationDenied
from .public_charge import ENABLE, FIELDS, charge_options
from homeassistant.exceptions import HomeAssistantError


def _password_selector():
    return selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))


class ZendureTotalsOptionsFlow(config_entries.OptionsFlow):
    """The Cloud Key and experimental account connection are independent."""

    async def async_step_init(self, user_input=None):
        errors = {}
        existing = dict(self.config_entry.options)
        mode = existing.get(MODE, DISABLED)
        if mode not in MODES:
            mode = DISABLED
        account_enabled = False
        control_enabled = bool(existing.get(CONTROL_ENABLED, False))
        region = existing.get(ACCOUNT_REGION, "eu")
        if region not in REGIONS:
            region = "eu"
        if user_input is not None:
            mode = user_input[MODE]
            account_enabled = False
            region = user_input[ACCOUNT_REGION]
            control_enabled = user_input.get(CONTROL_ENABLED, False)
            updated = {k: v for k, v in existing.items() if k not in (KEY, *ACCOUNT_FIELDS)}
            updated[MODE] = mode
            updated[ACCOUNT_ENABLED] = False
            updated[CONTROL_ENABLED] = control_enabled
            updated[ENABLE] = bool(user_input.get(ENABLE, False))
            for field in FIELDS.values():
                updated[field] = user_input.get(field, "").strip()
            if updated[ENABLE]:
                try:
                    charge_options(updated)
                    if not control_enabled:
                        raise HomeAssistantError("HEMS requis")
                except HomeAssistantError:
                    errors["base"] = "charge_config_invalid"
            if mode == MANUAL:
                key = user_input.get(KEY, "").strip()
                if not key and existing.get(MODE) == MANUAL:
                    key = existing.get(KEY, "")
                updated[KEY] = key
            if control_enabled:
                updated[ACCOUNT_REGION] = region
                updated[ACCOUNT_USER] = user_input.get(ACCOUNT_USER, "").strip() or existing.get(ACCOUNT_USER, "")
                updated[ACCOUNT_PASSWORD] = user_input.get(ACCOUNT_PASSWORD, "") or existing.get(ACCOUNT_PASSWORD, "")
            try:
                await check_cloud(self.hass, mode, updated)
            except CloudError as err:
                errors["base"] = str(err)
            except Exception:
                errors["base"] = "cannot_connect"
            # Saving settings must never open the exclusive app session.
            # Validate credentials locally; the first switch command verifies authorization.
            if not errors and control_enabled:
                try:
                    AccountProvider(async_get_clientsession(self.hass), updated)
                except AuthorizationDenied:
                    errors["base"] = "hems_credentials_missing"
            if not errors:
                updated.pop("hems_read_probe_success", None)
                if not control_enabled:
                    updated.pop(ACCOUNT_USER, None)
                    updated.pop(ACCOUNT_PASSWORD, None)
                updated[ACCOUNT_ENABLED] = False
                return self.async_create_entry(title="", data=updated)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Required(MODE, default=mode): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=list(MODES), translation_key="cloud_mode",
                                                  mode=selector.SelectSelectorMode.DROPDOWN)),
                vol.Optional(KEY): _password_selector(),
                vol.Required(CONTROL_ENABLED, default=control_enabled): bool,
                vol.Required(ACCOUNT_REGION, default=region): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=list(REGIONS), translation_key="hems_account_region",
                                                  mode=selector.SelectSelectorMode.DROPDOWN)),
                vol.Optional(ACCOUNT_USER): str,
                vol.Optional(ACCOUNT_PASSWORD): _password_selector(),
                vol.Required(ENABLE, default=existing.get(ENABLE, False)): bool,
                **{vol.Optional(field, default=existing.get(field, "")): str for field in FIELDS.values()},
            }),
            errors=errors,
        )
