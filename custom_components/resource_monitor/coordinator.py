"""Data coordinator for the System Monitor integration."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from datetime import timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# Budget for a single /api/... call. Kept per-request (not per-session) so a
# slow /api/system can never starve the container fetch, and short enough to
# stay under even the smallest poll interval.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=8)


@dataclass(frozen=True)
class MonitorData:
    """Snapshot from the monitor."""

    system: dict = field(default_factory=dict)
    containers: list[dict] = field(default_factory=list)
    container_error: str | None = None


def interval_seconds(raw: object) -> int:
    """Clamp a scan interval to MIN_SCAN_INTERVAL, tolerating junk values.

    Public: the config and options flows use it as well.
    """
    try:
        seconds = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        seconds = DEFAULT_SCAN_INTERVAL
    return max(MIN_SCAN_INTERVAL, seconds)


async def _json_or_none(resp: aiohttp.ClientResponse) -> object | None:
    """Decode a JSON body, tolerating non-JSON error pages."""
    try:
        return await resp.json(content_type=None)
    except (ValueError, aiohttp.ContentTypeError):
        return None


class ResourceMonitorCoordinator(DataUpdateCoordinator[MonitorData]):
    """Polls /api/system and /api/containers on the monitor."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        # The token is a credential and lives only in entry.data (the reauth
        # flow rewrites it there). Only the poll interval is options-tunable.
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}.{entry.entry_id}",
            update_interval=timedelta(
                seconds=interval_seconds(
                    entry.options.get(
                        CONF_SCAN_INTERVAL,
                        entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                    )
                )
            ),
        )
        self.url = str(entry.data[CONF_URL]).rstrip("/")
        self.token = str(entry.data.get(CONF_TOKEN) or "").strip() or None

    async def _async_get(
        self, session: aiohttp.ClientSession, path: str
    ) -> tuple[int, object | None]:
        """GET a monitor path, retrying with ?token= if headers get stripped.

        The Authorization header is tried first because it keeps the token out
        of URLs. Some reverse proxies drop it, so the dashboard's own
        ?token=<token> scheme is used as a fallback for 401/403 responses.
        """
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        url = f"{self.url}{path}"
        async with session.get(
            url, headers=headers, timeout=REQUEST_TIMEOUT
        ) as resp:
            status = resp.status
            body = await _json_or_none(resp)
        if status in (401, 403) and self.token:
            async with session.get(
                url, params={"token": self.token}, timeout=REQUEST_TIMEOUT
            ) as retry:
                return retry.status, await _json_or_none(retry)
        return status, body

    async def _async_update_data(self) -> MonitorData:
        """Fetch system metrics, keeping last-known containers on failure."""
        session = async_get_clientsession(self.hass)
        previous = self.data_or_none

        try:
            status, system = await self._async_get(session, "/api/system")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Cannot reach monitor at {self.url}: {err}") from err
        if status in (401, 403):
            raise ConfigEntryAuthFailed(
                "The monitor rejected the token "
                f"(HTTP {status}); update the token in the integration."
            )
        if status != 200 or not isinstance(system, dict):
            raise UpdateFailed(f"Monitor at {self.url} returned HTTP {status}")

        # Docker may be down while the host itself is fine: keep the last
        # snapshot, surface the error on the diagnostic status sensor, and
        # log the transition.
        containers = list(previous.containers) if previous else []
        container_error = previous.container_error if previous else None

        try:
            cstatus, payload = await self._async_get(session, "/api/containers")
        except (aiohttp.ClientError, TimeoutError) as err:
            container_error = f"Docker stats unavailable: {err}"
        else:
            if cstatus in (401, 403):
                raise ConfigEntryAuthFailed(
                    "The monitor rejected the token for container stats "
                    f"(HTTP {cstatus})."
                )
            if isinstance(payload, dict) and payload.get("error"):
                # The monitor answers Docker failures with 503 + {"error": msg}.
                container_error = str(payload["error"])
            elif cstatus == 200 and isinstance(payload, dict):
                containers = [
                    c for c in (payload.get("containers") or []) if isinstance(c, dict)
                ]
                container_error = None
            elif cstatus == 200 and isinstance(payload, list):
                containers = [c for c in payload if isinstance(c, dict)]
                container_error = None
            else:
                container_error = f"Docker stats unavailable (HTTP {cstatus})"

        previous_error = previous.container_error if previous else None
        if container_error != previous_error:
            if container_error:
                _LOGGER.warning("Container stats unavailable: %s", container_error)
            else:
                _LOGGER.info("Container stats recovered")

        return MonitorData(
            system=system,
            containers=containers,
            container_error=container_error,
        )
