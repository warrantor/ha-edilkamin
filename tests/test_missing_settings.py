"""Tests for stoves whose cloud response has no settings ("nvm") section."""

from unittest.mock import AsyncMock, Mock, patch

from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.edilkamin import binary_sensor, climate, fan, sensor, switch
from custom_components.edilkamin.api.edilkamin_async_api import (
    EdilkaminAsyncApi,
    SettingsUnavailableError,
)
from custom_components.edilkamin.const import DOMAIN
from custom_components.edilkamin.coordinator import EdilkaminCoordinator

API_MODULE = "custom_components.edilkamin.api.edilkamin_async_api"
MAC = "aabbccddeeff"
INFO = {
    "mac_address": MAC,
    "status": {
        "commands": {"power": True},
        "temperatures": {"enviroment": 18.9, "puffer": 0, "boiler": 0},
        "flags": {
            "is_pellet_in_reserve": False,
            "is_airkare_active": False,
            "is_relax_active": False,
        },
        "state": {"operational_phase": 2, "actual_power": 3},
        "pellet": {"autonomy_time": 2400},
    },
}


@pytest.fixture
def coordinator():
    """Create a real coordinator holding a response without settings."""
    coordinator = EdilkaminCoordinator(Mock(), "user", "pass", MAC)
    coordinator._device_info = coordinator.data = INFO
    return coordinator


@pytest.fixture
def api():
    """Create the real API wrapper with a shared token."""
    return EdilkaminAsyncApi(
        MAC, "user", "pass", Mock(), token_provider=AsyncMock(return_value="jwt")
    )


async def setup_platform(platform, api, coordinator):
    """Set up a platform and return its entities."""
    hass = Mock(data={DOMAIN: {"entry": api, "coordinator": coordinator}})
    add_entities = Mock()
    await platform.async_setup_entry(hass, Mock(entry_id="entry"), add_entities)
    return add_entities.call_args[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [binary_sensor, climate, fan, sensor, switch])
async def test_platform_loads_and_updates(platform, api, coordinator):
    """Every platform loads, and its entities handle an update."""
    entities = await setup_platform(platform, api, coordinator)

    assert entities
    for entity in entities:
        entity.async_write_ha_state = Mock()
        if hasattr(entity, "_handle_coordinator_update"):
            entity._handle_coordinator_update()
            entity.async_write_ha_state.assert_called()


@pytest.mark.asyncio
async def test_climate_keeps_live_values(api, coordinator):
    """Live values are shown; settings are unknown instead of wrong."""
    (entity,) = await setup_platform(climate, api, coordinator)
    entity.async_write_ha_state = Mock()

    entity._handle_coordinator_update()

    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.current_temperature == 18.9
    assert entity.target_temperature is None
    assert entity.fan_mode is None
    assert entity.preset_mode is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("seconds", "details"), [(None, None), (600, "10:0 min")])
async def test_standby_waiting_time_attribute(api, coordinator, seconds, details):
    """The waiting time is only listed when the cloud returned it."""
    coordinator.get_standby_waiting_time = Mock(return_value=seconds)

    entity = switch.EdilkaminStandByModeSwitch(api, coordinator)

    assert entity.extra_state_attributes.get("details") == details


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["async_turn_on", "async_turn_off"])
async def test_standby_reports_missing_settings(api, coordinator, action):
    """Standby shows a clear error and sends nothing to the stove."""
    entity = switch.EdilkaminStandByModeSwitch(api, coordinator)

    with (
        patch(f"{API_MODULE}.edilkamin.device_info", AsyncMock(return_value=INFO)),
        patch(f"{API_MODULE}.edilkamin.mqtt_command", AsyncMock()) as command,
        pytest.raises(HomeAssistantError, match="did not return") as error,
    ):
        await getattr(entity, action)()

    assert isinstance(error.value, SettingsUnavailableError)
    command.assert_not_called()
