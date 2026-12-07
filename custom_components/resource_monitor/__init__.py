"""System Monitor integration: host CPU/RAM and Docker container stats."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_TOKEN
from .coordinator import ResourceMonitorCoordinator

PLATFORMS = ("sensor",)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the integration from a config entry."""
    # 0.1.x let the options flow override the token from entry.options,
    # which silently defeated re-authentication (reauth writes entry.data).
    # The token now lives only in entry.data; migrate any leftover options
    # token so the effective value stays what 0.1.x was using.
    if CONF_TOKEN in entry.options:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_TOKEN: entry.options[CONF_TOKEN]},
            options={
                key: value
                for key, value in entry.options.items()
                if key != CONF_TOKEN
            },
        )

    coordinator = ResourceMonitorCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
