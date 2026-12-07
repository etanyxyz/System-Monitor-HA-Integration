"""Config and options flow for the System Monitor integration."""

from __future__ import annotations

from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_URL,
    CONFIG_FLOW_VERSION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)
from .coordinator import REQUEST_TIMEOUT, interval_seconds

# The token is a credential: mask it in the UI.
_TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

# vol.Optional's default pre-fills the interval field; the selector bounds it.
_INTERVAL_SELECTOR = NumberSelector(
    NumberSelectorConfig(min=MIN_SCAN_INTERVAL, step=1, mode=NumberSelectorMode.BOX)
)


class MonitorError(HomeAssistantError):
    """Raised when the monitor cannot be reached or rejects the token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def clean_url(value: Any) -> str:
    """Normalize a monitor URL: require/assume http, strip trailing slashes."""
    url = str(value).strip()
    if not url:
        raise vol.Invalid("empty URL")
    if "://" not in url:
        url = f"http://{url}"
    if not url.lower().startswith(("http://", "https://")):
        raise vol.Invalid("non-http scheme")
    if not url.split("://", 1)[1]:
        raise vol.Invalid("missing host")
    return url.rstrip("/")


def _user_schema() -> vol.Schema:
    # Keep this schema JSON-serializable: Home Assistant sends it to the
    # frontend, which cannot render bare callables. URL normalization
    # therefore happens in async_step_user instead of a vol.All validator.
    return vol.Schema(
        {
            vol.Required(
                CONF_URL, description={"suggested_value": "http://127.0.0.1:1010"}
            ): str,
            vol.Optional(CONF_TOKEN, default=""): _TOKEN_SELECTOR,
            vol.Optional(
                CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
            ): _INTERVAL_SELECTOR,
        }
    )


def _reauth_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_TOKEN): _TOKEN_SELECTOR})


def _options_schema(entry: ConfigEntry) -> vol.Schema:
    # The effective token/interval after setup-time migration: token lives
    # only in data; the interval may be overridden through options.
    interval = interval_seconds(
        entry.options.get(
            CONF_SCAN_INTERVAL,
            entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
    )
    return vol.Schema(
        {
            vol.Optional(
                CONF_TOKEN, default=str(entry.data.get(CONF_TOKEN, ""))
            ): _TOKEN_SELECTOR,
            vol.Optional(CONF_SCAN_INTERVAL, default=interval): _INTERVAL_SELECTOR,
        }
    )


async def _async_validate(hass: HomeAssistant, url: str, token: str) -> None:
    """Connect to the monitor and verify the URL (and token, if set)."""
    # Defensive normalize: stored URLs were cleaned at creation, but a
    # hand-edited .storage entry must not produce double-slash request paths.
    url = str(url).strip().rstrip("/")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            f"{url}/api/system", headers=headers, timeout=REQUEST_TIMEOUT
        ) as resp:
            status = resp.status
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError) as err:
        raise MonitorError("cannot_connect") from err
    if status in (401, 403):
        raise MonitorError("invalid_auth")
    if status != 200:
        raise MonitorError("unknown")


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up a System Monitor instance."""

    VERSION = CONFIG_FLOW_VERSION

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First-time setup: URL, optional token, scan interval."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                url = clean_url(user_input[CONF_URL])
            except vol.Invalid:
                errors["base"] = "invalid_url"
            else:
                token = user_input.get(CONF_TOKEN, "").strip()
                try:
                    await _async_validate(self.hass, url, token)
                except MonitorError as err:
                    errors["base"] = err.reason
                else:
                    await self.async_set_unique_id(url)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=url,
                        data={
                            CONF_URL: url,
                            CONF_TOKEN: token,
                            CONF_SCAN_INTERVAL: interval_seconds(
                                user_input[CONF_SCAN_INTERVAL]
                            ),
                        },
                    )
        return self.async_show_form(
            step_id="user", data_schema=_user_schema(), errors=errors
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """The monitor rejected the stored token; ask for a new one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for a new token for the existing entry."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_TOKEN].strip()
            try:
                await _async_validate(self.hass, str(entry.data[CONF_URL]), token)
            except MonitorError as err:
                errors["base"] = err.reason
            else:
                # The token goes to entry.data (its single home since 0.1.5).
                # Also replace options wholesale: an entry configured by an
                # old version may still hold a token override there, which
                # would keep winning over the fresh one otherwise.
                # async_update_reload_and_abort is a callback, not a coroutine —
                # awaiting it (as 0.1.4 did) raised TypeError, so the reauth flow
                # was broken twice over: the crash here, and the options token
                # precedence fixed above.
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_TOKEN: token},
                    options={
                        key: value
                        for key, value in entry.options.items()
                        if key != CONF_TOKEN
                    },
                    reason="reauth_successful",
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_reauth_schema(),
            errors=errors,
            description_placeholders={"url": entry.data.get(CONF_URL, "")},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        entry: ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Edit the token and poll interval without re-adding the entry."""
        return MonitorOptionsFlow()


class MonitorOptionsFlow(config_entries.OptionsFlowWithReload):
    """Options flow: token (stored in entry.data) and poll interval."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate the new token, then save and reload the entry."""
        entry = self.config_entry
        url = str(entry.data[CONF_URL])
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input.get(CONF_TOKEN, "").strip()
            try:
                await _async_validate(self.hass, url, token)
            except MonitorError as err:
                errors["base"] = err.reason
            else:
                # Credentials belong in entry.data, not options: the reauth
                # flow only writes data, so options must never shadow it.
                if token != str(entry.data.get(CONF_TOKEN, "")):
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_TOKEN: token}
                    )
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_SCAN_INTERVAL: interval_seconds(
                            user_input[CONF_SCAN_INTERVAL]
                        )
                    },
                )
        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema(entry),
            errors=errors,
            description_placeholders={"url": url},
        )
