"""Tests for the async API wrapper token sharing and non-blocking calls."""

import json
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.exceptions import HomeAssistantError
import httpx
import pytest

from custom_components.edilkamin.api.edilkamin_async_api import (
    CloudUnreachableError,
    CommandRejectedError,
    EdilkaminAsyncApi,
    StoveNotRespondingError,
)
from custom_components.edilkamin.binary_sensor import EdilkaminCheckBinarySensor

MODULE = "custom_components.edilkamin.api.edilkamin_async_api"
MAC = "AA:BB:CC:DD:EE:FF"


class DummyHass:
    """Minimal hass stub running executor jobs inline."""

    async def async_add_executor_job(self, func, *args, **kwargs):
        return func(*args, **kwargs)


@pytest.mark.asyncio
async def test_get_token_uses_token_provider_instead_of_sign_in():
    """A shared token provider is reused instead of signing in on every call."""
    token_provider = AsyncMock(return_value="shared.jwt")
    api = EdilkaminAsyncApi(
        MAC, "user", "pass", DummyHass(), token_provider=token_provider
    )

    with patch(f"{MODULE}.edilkamin.sign_in") as mock_sign_in:
        token = await api.get_token()

    assert token == "shared.jwt"  # noqa: S105
    token_provider.assert_awaited_once()
    mock_sign_in.assert_not_called()


@pytest.mark.asyncio
async def test_get_token_without_provider_falls_back_to_sign_in():
    """Without a provider (e.g. config flow) the wrapper still signs in."""
    api = EdilkaminAsyncApi(MAC, "user", "pass", DummyHass())

    with patch(f"{MODULE}.edilkamin.sign_in", return_value="fresh.jwt") as mock_sign_in:
        token = await api.get_token()

    assert token == "fresh.jwt"  # noqa: S105
    mock_sign_in.assert_called_once_with("user", "pass")


def make_api(hass=None):
    """Create an API wrapper with a shared token."""
    return EdilkaminAsyncApi(
        MAC,
        "user",
        "pass",
        hass or Mock(),
        token_provider=AsyncMock(return_value="shared.jwt"),
    )


def patch_client(handler):
    """Answer the wrapper's requests with a handler."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return patch(f"{MODULE}.get_async_client", return_value=client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "body", "timeout"),
    [
        ("enable_power", {"name": "power", "value": 1}, 20),
        ("check", {"name": "check", "value": False}, 9),
    ],
)
async def test_command_request(method, body, timeout):  # noqa: ASYNC109
    """Commands are sent natively, waiting long enough for the stove."""
    hass = Mock()
    hass.async_add_executor_job = AsyncMock()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json="executed")

    with patch_client(handler):
        await getattr(make_api(hass), method)()

    (request,) = requests
    assert request.method == "PUT"
    assert str(request.url) == "https://the-mind-api.edilkamin.com/mqtt/command"
    assert request.headers["Authorization"] == "Bearer shared.jwt"
    assert json.loads(request.content) == {"mac_address": "aabbccddeeff", **body}
    assert request.extensions["timeout"]["read"] == timeout
    hass.async_add_executor_job.assert_not_called()


@pytest.mark.asyncio
async def test_get_info_awaits_device_info_without_executor():
    """Reading device info is awaited natively, never via an executor thread."""
    hass = Mock()
    hass.async_add_executor_job = AsyncMock()
    api = EdilkaminAsyncApi(
        MAC, "user", "pass", hass, token_provider=AsyncMock(return_value="shared.jwt")
    )

    with patch(f"{MODULE}.edilkamin.device_info", new_callable=AsyncMock) as mock_info:
        mock_info.return_value = {"nvm": {}}
        result = await api.get_info()

    assert result == {"nvm": {}}
    mock_info.assert_awaited_once_with("shared.jwt", MAC)
    hass.async_add_executor_job.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            400,
            {"json": "Old value not found: nvm.user_parameters.language"},
            "rejected the command auto_mode (HTTP 400): Old value not found: "
            "nvm.user_parameters.language. The cloud has no stored settings "
            "for this stove.",
        ),
        (
            401,
            {"json": {"serviceError": "No Authorization", "error": "secret-id"}},
            "(HTTP 401): No Authorization",
        ),
        (
            400,
            {"json": 'Bad command: {"mac_address":"aabbccddeeff"}'},
            '(HTTP 400): Bad command: {"mac_address":"<id>"}',
        ),
        (502, {"text": "<html>"}, "(HTTP 502): no reason given"),
    ],
)
async def test_rejected_command_shows_the_reason(status, body, expected):
    """The reason sent by the cloud reaches the user, without any IDs."""
    with (
        patch_client(lambda _: httpx.Response(status, **body)),
        pytest.raises(CommandRejectedError) as error,
    ):
        await make_api().enable_auto_mode()

    assert isinstance(error.value, HomeAssistantError)
    assert str(error.value).endswith(expected)
    assert "secret-id" not in str(error.value)
    assert "aabbccddeeff" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (httpx.ReadTimeout("slow"), StoveNotRespondingError),
        (httpx.Response(504, json="Device timeout"), StoveNotRespondingError),
        (httpx.ConnectError("down"), CloudUnreachableError),
    ],
)
async def test_unanswered_command(outcome, expected):
    """An unanswered command gives a short error and is not sent again."""
    handler = Mock(side_effect=[outcome])

    with patch_client(handler), pytest.raises(expected) as error:
        await make_api().enable_power()

    assert isinstance(error.value, HomeAssistantError)
    handler.assert_called_once()


@pytest.mark.asyncio
async def test_check_sensor_logs_an_outage_once(caplog):
    """The check sensor warns once per outage, without a traceback."""
    api = Mock()
    error = StoveNotRespondingError("check")
    api.check = AsyncMock(side_effect=[error, error, None, error])
    sensor = EdilkaminCheckBinarySensor(api)
    sensor.async_write_ha_state = Mock()

    states = []
    for _ in range(4):
        await sensor.async_update()
        states.append(sensor.is_on)

    assert states == [True, True, False, True]
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING"]
    assert all(r.exc_info is None for r in caplog.records)
