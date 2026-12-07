"""Regression tests for the fixes in 0.1.5.

Targets issue #1 (reauth vs options token), #2 (dead container_error),
#5 (orphan container devices), #4/#6 (shared clientsession + per-request
timeouts — implicitly: the mock only intercepts HA's shared session), and
the credential-storage contract behind #8.

Note on aioclient_mock: the first registered match for a URL answers every
request; to change a response mid-test, call clear_requests() and register
the full next set (this mirrors the pattern used by HA core tests).
"""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.resource_monitor.const import (
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_URL,
    DOMAIN,
)

URL = "http://monitor.example:1010"
SYSTEM_URL = f"{URL}/api/system"
CONTAINERS_URL = f"{URL}/api/containers"

SYSTEM = {
    "cpu": {
        "overall_percent": 4.0,
        "per_core_percent": [4.0, 4.0],
        "cores": 2,
        "load_avg": [0.1, 0.2, 0.3],
    },
    "memory": {
        "total_bytes": 8000,
        "used_bytes": 4000,
        "available_bytes": 4000,
        "percent": 50.0,
        "swap_total_bytes": 2000,
        "swap_used_bytes": 200,
        "swap_percent": 10.0,
    },
    "uptime_seconds": 3600,
    "boot_time": 1600000000,
}

CONTAINER = {
    "id": "abc123",
    "name": "nginx",
    "image": "nginx:latest",
    "status": "Up 2 hours",
    "health": None,
    "cpu_percent": 1.5,
    "memory_usage_bytes": 20000000,
    "memory_limit_bytes": 100000000,
    "memory_percent": 20.0,
}

CONTAINERS_OK = {"containers": [CONTAINER]}

DOCKER_DOWN_BODY = {"error": "Cannot connect to the Docker daemon"}


def _mock_all(aioclient_mock, containers=None, containers_status=200) -> None:
    """Register the full next answer set for one poll cycle."""
    aioclient_mock.get(SYSTEM_URL, json=SYSTEM)
    if containers_status == 200:
        aioclient_mock.get(CONTAINERS_URL, json=containers or CONTAINERS_OK)
    else:
        aioclient_mock.get(
            CONTAINERS_URL,
            status=containers_status,
            json=containers or DOCKER_DOWN_BODY,
        )


async def _setup(hass: HomeAssistant, aioclient_mock, token: str = "t1"):
    """Create the entry through the user flow and return it."""
    _mock_all(aioclient_mock)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
        data={CONF_URL: URL, CONF_TOKEN: token, CONF_SCAN_INTERVAL: 10},
    )
    assert result["type"] == "create_entry"
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _last_auth_header(aioclient_mock, url: str) -> str:
    for call in reversed(aioclient_mock.mock_calls):
        if url in str(call[1]):
            return call[3].get("Authorization", "")
    raise AssertionError(f"no recorded call for {url}")


async def test_user_flow_stores_token_in_data_only(hass, aioclient_mock):
    """Issue #1 contract: the credential lives in entry.data."""
    entry = await _setup(hass, aioclient_mock)
    assert entry.data[CONF_TOKEN] == "t1"
    assert CONF_TOKEN not in entry.options
    assert entry.unique_id == URL
    assert _last_auth_header(aioclient_mock, SYSTEM_URL) == "Bearer t1"


async def test_options_saves_token_to_data(hass, aioclient_mock):
    """Issue #1: options flow must not park the token in options."""
    entry = await _setup(hass, aioclient_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_TOKEN: "t2", CONF_SCAN_INTERVAL: 15}
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert entry.data[CONF_TOKEN] == "t2"
    assert CONF_TOKEN not in entry.options
    assert entry.options[CONF_SCAN_INTERVAL] == 15
    # The reload picked the new token up.
    assert _last_auth_header(aioclient_mock, SYSTEM_URL) == "Bearer t2"


async def test_setup_migrates_legacy_options_token(hass, aioclient_mock):
    """Issue #1: 0.1.x entries with an options token heal on next load."""
    entry = await _setup(hass, aioclient_mock)
    hass.config_entries.async_update_entry(
        entry, options={CONF_TOKEN: "legacy", CONF_SCAN_INTERVAL: 20}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_TOKEN] == "legacy"
    assert CONF_TOKEN not in entry.options
    assert _last_auth_header(aioclient_mock, SYSTEM_URL) == "Bearer legacy"


async def test_reauth_updates_data_and_clears_legacy_options(hass, aioclient_mock):
    """Issue #1: reauth must win over any stale options token."""
    entry = await _setup(hass, aioclient_mock)
    hass.config_entries.async_update_entry(
        entry, options={CONF_TOKEN: "stale", CONF_SCAN_INTERVAL: 30}
    )
    entry.async_start_reauth(hass, data=dict(entry.data))
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    flow = flows[0]
    assert flow["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input={CONF_TOKEN: "t3"}
    )
    await hass.async_block_till_done()
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == "t3"
    assert CONF_TOKEN not in entry.options
    assert entry.options[CONF_SCAN_INTERVAL] == 30
    assert entry.state is ConfigEntryState.LOADED
    assert _last_auth_header(aioclient_mock, SYSTEM_URL) == "Bearer t3"


async def test_docker_failure_surfaced_on_status_sensor(hass, aioclient_mock):
    """Issue #2: container_error must reach a visible entity."""
    entry = await _setup(hass, aioclient_mock)
    assert entry.runtime_data.data.container_error is None

    aioclient_mock.clear_requests()
    _mock_all(aioclient_mock, containers_status=503)
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.data.container_error == "Cannot connect to the Docker daemon"

    registry = er.async_get(hass)
    status_eid = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{URL}:containers_status"
    )
    assert status_eid is not None
    state = hass.states.get(status_eid)
    assert state.state == "error"
    assert state.attributes["error"] == "Cannot connect to the Docker daemon"

    # Container sensors keep the last live values (they are not zeroed).
    cpu_eid = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{URL}:container:abc123:cpu"
    )
    assert hass.states.get(cpu_eid).state == "1.5"

    # Recovery flips the sensor back and clears the error.
    aioclient_mock.clear_requests()
    _mock_all(aioclient_mock)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(status_eid).state == "ok"
    assert entry.runtime_data.data.container_error is None


async def test_auth_failure_starts_reauth_flow(hass, aioclient_mock):
    """A 401 on the shared session still escalates to a reauth flow."""
    entry = await _setup(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(SYSTEM_URL, status=401, json={"error": "unauthorized"})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert entry.runtime_data.last_update_success is False
    flows = hass.config_entries.flow.async_progress()
    assert any(
        f["context"].get("entry_id") == entry.entry_id
        and f["context"]["source"] == "reauth"
        for f in flows
    )


async def test_container_device_removed_when_container_vanishes(
    hass, aioclient_mock
):
    """Issue #5: the device entry must go with the container's last entities."""
    entry = await _setup(hass, aioclient_mock)
    dev_registry = dr.async_get(hass)
    assert dev_registry.async_get_device_by_identifier(
        (DOMAIN, f"{URL}:container:abc123"), entry.entry_id
    ) is not None  # existed while the container ran

    aioclient_mock.clear_requests()
    _mock_all(aioclient_mock, containers={"containers": []})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert dev_registry.async_get_device_by_identifier(
        (DOMAIN, f"{URL}:container:abc123"), entry.entry_id
    ) is None
    # The host device itself must survive.
    assert (
        dev_registry.async_get_device_by_identifier((DOMAIN, URL), entry.entry_id)
        is not None
    )


async def test_min_interval_clamped(hass, aioclient_mock):
    """A sub-minimum or junk interval is clamped, not crashed on."""
    entry = await _setup(hass, aioclient_mock)
    hass.config_entries.async_update_entry(entry, options={CONF_SCAN_INTERVAL: "junk"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.update_interval.total_seconds() >= 2
