"""Config flow for SmartTherm integration with HTTPS, reauth, and mode selection."""
from __future__ import annotations

import json
import async_timeout
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import (
    CONF_MODE,
    DOMAIN,
    MODE_CLOUD_ONLY,
    MODE_HYBRID,
    MODE_LOCAL_ONLY,
    OCSTAT_API_BASE,
)

MODE_OPTIONS = [
    SelectOptionDict(value=MODE_HYBRID, label="Hybrid (Local TCP + Cloud)"),
    SelectOptionDict(value=MODE_LOCAL_ONLY, label="Local Only (TCP 8805)"),
    SelectOptionDict(value=MODE_CLOUD_ONLY, label="Cloud Only (OCStat API)"),
]


async def _async_login(hass, email: str, password: str) -> tuple[str | None, str | None, str | None]:
    """Authenticate with OCStat HTTPS API and return (token, user_id, error_key)."""
    url = f"{OCSTAT_API_BASE}/login"
    payload = {"email": email, "password": password, "type": "1"}
    headers = {
        "User-Agent": "OCS100/6.2.0 (iPhone; iOS 27.0; Scale/3.00)",
    }

    session = async_get_clientsession(hass)
    try:
        async with async_timeout.timeout(10):
            async with session.post(url, data=payload, headers=headers) as response:
                text = await response.text()
                try:
                    res_data = json.loads(text)
                except json.JSONDecodeError:
                    return None, None, "cannot_connect"

                if res_data.get("statu"):
                    user_info = res_data.get("user", {})
                    token = user_info.get("token")
                    user_id = str(user_info.get("id", ""))
                    if token and user_id:
                        return token, user_id, None
                return None, None, "invalid_auth"
    except Exception:
        return None, None, "cannot_connect"


class SmartThermConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for SmartTherm."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> SmartThermOptionsFlow:
        """Return the options flow."""
        return SmartThermOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Handle the initial step."""
        errors = {}
        if user_input is not None:
            mode = user_input.get(CONF_MODE, MODE_HYBRID)
            email = user_input.get("email", "").strip()
            password = user_input.get("password", "")

            if mode == MODE_LOCAL_ONLY:
                return self.async_create_entry(
                    title="SmartTherm (Local)",
                    data={
                        CONF_MODE: MODE_LOCAL_ONLY,
                        "email": email,
                        "token": "",
                        "user_id": "",
                    },
                )

            if not email or not password:
                errors["base"] = "invalid_auth"
            else:
                token, user_id, err = await _async_login(self.hass, email, password)
                if err:
                    errors["base"] = err
                else:
                    return self.async_create_entry(
                        title=f"SmartTherm ({email})",
                        data={
                            CONF_MODE: mode,
                            "email": email,
                            "token": token,
                            "user_id": user_id,
                        },
                    )

        schema = vol.Schema(
            {
                vol.Required(CONF_MODE, default=MODE_HYBRID): SelectSelector(
                    SelectSelectorConfig(
                        options=MODE_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional("email", default=""): cv.string,
                vol.Optional("password", default=""): cv.string,
            }
        )

        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    async def async_step_reauth(self, entry_data):
        """Handle re-authentication when the token expires."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Confirm re-authentication credentials."""
        errors = {}
        reauth_entry = self._get_reauth_entry()
        default_email = reauth_entry.data.get("email", "")

        if user_input is not None:
            email = user_input.get("email", "").strip()
            password = user_input.get("password", "")
            token, user_id, err = await _async_login(self.hass, email, password)
            if err:
                errors["base"] = err
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={
                        "email": email,
                        "token": token,
                        "user_id": user_id,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required("email", default=default_email): cv.string,
                vol.Required("password"): cv.string,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors
        )


class SmartThermOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for SmartTherm."""

    async def async_step_init(self, user_input=None):
        """Manage the SmartTherm connection mode."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_mode = self.config_entry.options.get(
            CONF_MODE, self.config_entry.data.get(CONF_MODE, MODE_HYBRID)
        )

        schema = vol.Schema(
            {
                vol.Required(CONF_MODE, default=current_mode): SelectSelector(
                    SelectSelectorConfig(
                        options=MODE_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
