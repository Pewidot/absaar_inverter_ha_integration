"""Config flow for Absaar Inverter integration."""

import asyncio
import ipaddress
import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components import network
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from .api import AbsaarAPI, AbsaarAuthError, AbsaarConnectionError
from .const import (
    CONF_CONNECTION_TYPE,
    CONF_DATALOGGER_IP,
    CONF_DATALOGGER_PASSWORD,
    CONF_DATALOGGER_URL,
    CONF_DATALOGGER_USERNAME,
    CONF_IP_CHECK_INTERVAL,
    CONF_LISTENER_IP,
    CONF_POLL_DELAY,
    CONF_SERIAL,
    CONNECTION_TYPE_CLOUD,
    CONNECTION_TYPE_LOCAL,
    DEFAULT_DATALOGGER_PASSWORD,
    DEFAULT_DATALOGGER_USERNAME,
    DEFAULT_IP_CHECK_INTERVAL,
    DEFAULT_POLL_DELAY,
    DEFAULT_PORT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# Hides the password while typing
PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)

STEP_CLOUD_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)

STEP_LOCAL_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1024, max=65535)
        ),
        vol.Optional(CONF_SERIAL, default=""): str,
        vol.Optional(CONF_POLL_DELAY, default=DEFAULT_POLL_DELAY): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=60)
        ),
        vol.Optional(CONF_DATALOGGER_IP, default=""): str,
        vol.Optional(CONF_DATALOGGER_URL, default=""): str,
        vol.Optional(
            CONF_DATALOGGER_USERNAME, default=DEFAULT_DATALOGGER_USERNAME
        ): str,
        vol.Optional(
            CONF_DATALOGGER_PASSWORD, default=DEFAULT_DATALOGGER_PASSWORD
        ): PASSWORD_SELECTOR,
        vol.Optional(CONF_LISTENER_IP, default=""): str,
        vol.Optional(
            CONF_IP_CHECK_INTERVAL, default=DEFAULT_IP_CHECK_INTERVAL
        ): vol.All(vol.Coerce(int), vol.Range(min=30, max=3600)),
    }
)


STEP_REAUTH_DATA_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR})


async def validate_credentials(
    hass: HomeAssistant, username: str, password: str
) -> dict:
    """Validate the user credentials by attempting to login.

    Raises AbsaarAuthError for rejected credentials and AbsaarConnectionError
    when the cloud cannot be reached.
    """
    api = AbsaarAPI(username, password)
    await hass.async_add_executor_job(api.authenticate)
    return {"token": api.token, "user_id": api.user_id}


async def _credential_errors(hass: HomeAssistant, username: str, password: str) -> dict:
    """Try the credentials and return form errors (empty when they work)."""
    try:
        await validate_credentials(hass, username, password)
    except AbsaarAuthError:
        return {"base": "invalid_auth"}
    except AbsaarConnectionError:
        return {"base": "cannot_connect"}
    except Exception:
        _LOGGER.exception("Unexpected error while validating Absaar credentials")
        return {"base": "unknown"}
    return {}


def _ip_errors(user_input: Mapping[str, Any]) -> dict[str, str]:
    """Check that the optional IP address fields hold IP addresses."""
    errors = {}
    for key in (CONF_DATALOGGER_IP, CONF_LISTENER_IP):
        value = str(user_input.get(key) or "").strip()
        if value:
            try:
                ipaddress.ip_address(value)
            except ValueError:
                errors[key] = "invalid_ip"
    return errors


async def _own_ip(hass: HomeAssistant) -> str:
    """Home Assistant's own address, offered as the datalogger destination."""
    try:
        return await network.async_get_source_ip(hass)
    except (HomeAssistantError, OSError):
        return ""


async def _port_is_free(port: int) -> bool:
    """Check that the local listener port can be bound."""
    try:
        server = await asyncio.start_server(lambda r, w: None, "0.0.0.0", port)
    except OSError:
        return False
    server.close()
    await server.wait_closed()
    return True


class AbsaarConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Absaar Inverter."""

    VERSION = 1

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        """Only local connections have settings to adjust."""
        return (
            config_entry.data.get(CONF_CONNECTION_TYPE, CONNECTION_TYPE_CLOUD)
            == CONNECTION_TYPE_LOCAL
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "AbsaarOptionsFlow":
        """Return the options flow handler."""
        return AbsaarOptionsFlow()

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        """Let the user pick between cloud and local connection."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[CONNECTION_TYPE_CLOUD, CONNECTION_TYPE_LOCAL],
        )

    async def async_step_cloud(self, user_input=None) -> ConfigFlowResult:
        """Configure a cloud (mini-ems.com) connection."""
        errors = {}

        if user_input is not None:
            errors = await _credential_errors(
                self.hass,
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
            )

            if not errors:
                # Same unique ID as pre-2.0.0 entries so upgrades stay compatible
                await self.async_set_unique_id(user_input[CONF_USERNAME])
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"Absaar ({user_input[CONF_USERNAME]})",
                    data={
                        **user_input,
                        CONF_CONNECTION_TYPE: CONNECTION_TYPE_CLOUD,
                    },
                )

        return self.async_show_form(
            step_id="cloud",
            data_schema=STEP_CLOUD_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth after the cloud rejected the stored password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> ConfigFlowResult:
        """Ask for a new password for the same cloud username."""
        entry = self._get_reauth_entry()
        username = entry.data[CONF_USERNAME]
        errors = {}

        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            errors = await _credential_errors(self.hass, username, password)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_PASSWORD: password}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_DATA_SCHEMA,
            description_placeholders={"username": username},
            errors=errors,
        )

    async def async_step_local(self, user_input=None) -> ConfigFlowResult:
        """Configure a local (direct TCP) connection."""
        errors = {}

        if user_input is not None:
            port = user_input[CONF_PORT]

            await self.async_set_unique_id(f"local_{port}")
            self._abort_if_unique_id_configured()

            errors = _ip_errors(user_input)
            if not errors and not await _port_is_free(port):
                errors["base"] = "port_in_use"
            if not errors:
                return self.async_create_entry(
                    title=f"Absaar Local (port {port})",
                    data={
                        **user_input,
                        CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
                    },
                )

        # The destination the datalogger needs is offered, not assumed
        suggested = user_input or {CONF_LISTENER_IP: await _own_ip(self.hass)}
        return self.async_show_form(
            step_id="local",
            data_schema=self.add_suggested_values_to_schema(
                STEP_LOCAL_DATA_SCHEMA, suggested
            ),
            errors=errors,
        )


class AbsaarOptionsFlow(OptionsFlow):
    """Adjust local-connection settings without re-creating the entry.

    Needed in practice because the datalogger's IP can change (DHCP) —
    re-creating the entry would orphan the entities' statistics.
    """

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        """Show and store the adjustable local settings."""
        entry = self.config_entry
        if (
            entry.data.get(CONF_CONNECTION_TYPE, CONNECTION_TYPE_CLOUD)
            != CONNECTION_TYPE_LOCAL
        ):
            return self.async_abort(reason="cloud_has_no_options")

        errors = {}
        if user_input is not None:
            errors = _ip_errors(user_input)
            if not errors:
                options = dict(user_input)
                # The datalogger's address lives in the entry data, where it
                # is also learned; empty means: learn it from the next
                # connection.
                datalogger_ip = str(options.pop(CONF_DATALOGGER_IP, "")).strip()
                data = {k: v for k, v in entry.data.items() if k != CONF_DATALOGGER_IP}
                if datalogger_ip:
                    data[CONF_DATALOGGER_IP] = datalogger_ip
                # Cleared fields are sent without a value; store them empty
                # so the value from the initial setup doesn't come back.
                for key in (CONF_DATALOGGER_URL, CONF_LISTENER_IP):
                    options[key] = str(options.get(key, "")).strip()
                # One update for both, so the entry reloads once
                self.hass.config_entries.async_update_entry(
                    entry, data=data, options=options
                )
                return self.async_create_entry(title="", data=options)

        def current(key, default):
            return entry.options.get(key, entry.data.get(key, default))

        schema = vol.Schema(
            {
                vol.Optional(CONF_DATALOGGER_IP): str,
                vol.Optional(CONF_DATALOGGER_URL): str,
                vol.Optional(
                    CONF_DATALOGGER_USERNAME,
                    default=current(
                        CONF_DATALOGGER_USERNAME, DEFAULT_DATALOGGER_USERNAME
                    ),
                ): str,
                vol.Optional(
                    CONF_DATALOGGER_PASSWORD,
                    default=current(
                        CONF_DATALOGGER_PASSWORD, DEFAULT_DATALOGGER_PASSWORD
                    ),
                ): PASSWORD_SELECTOR,
                vol.Optional(CONF_LISTENER_IP): str,
                vol.Optional(
                    CONF_POLL_DELAY,
                    default=current(CONF_POLL_DELAY, DEFAULT_POLL_DELAY),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=60)),
                vol.Optional(
                    CONF_IP_CHECK_INTERVAL,
                    default=current(CONF_IP_CHECK_INTERVAL, DEFAULT_IP_CHECK_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=30, max=3600)),
            }
        )
        # Free-text fields are suggestions, not defaults, so they can be cleared
        suggested = user_input or {
            CONF_DATALOGGER_IP: entry.data.get(CONF_DATALOGGER_IP, ""),
            CONF_DATALOGGER_URL: current(CONF_DATALOGGER_URL, ""),
            CONF_LISTENER_IP: current(CONF_LISTENER_IP, "") or await _own_ip(self.hass),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )
