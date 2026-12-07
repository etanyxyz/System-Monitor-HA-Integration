"""Shared fixtures for the System Monitor integration tests."""

import pytest


@pytest.fixture(autouse=True)
def _auto_enable_custom_integrations(enable_custom_integrations):
    """Make HA load the integration from ./custom_components/."""
    yield
