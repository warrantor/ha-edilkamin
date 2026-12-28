from collections.abc import Awaitable, Callable
import logging
import re

import edilkamin
from edilkamin.api import format_mac
from edilkamin.utils import get_endpoint, get_headers
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.httpx_client import get_async_client
import httpx

_LOGGER = logging.getLogger(__name__)

# The cloud waits about 15 seconds for the stove before it answers with a 504.
COMMAND_TIMEOUT = 20
# Home Assistant warns about entity updates that take over 10 seconds.
CHECK_TIMEOUT = 9


class EdilkaminAsyncApi:
    """Class to interact with the Edilkamin API."""

    def __init__(
        self,
        mac_address,
        username: str,
        password: str,
        hass: HomeAssistant,
        token_provider: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        """Initialize the class.

        ``token_provider`` lets the wrapper reuse an already cached token
        (e.g. the coordinator's) instead of signing in on every call.
        """
        self._hass = hass
        self._mac_address = mac_address
        self._username = username
        self._password = password
        self._token_provider = token_provider

    def get_mac_address(self):
        """Get the mac address."""
        return self._mac_address

    async def authenticate(self) -> bool:
        try:
            await self._hass.async_add_executor_job(
                edilkamin.sign_in, self._username, self._password
            )
        except Exception:  # noqa: BLE001
            return False
        else:
            return True

    async def set_temperature(self, value):
        """Modify the temperature."""
        await self.execute_command({"name": "enviroment_1_temperature", "value": value})

    async def enable_power(self):
        """Set the power status to on."""
        await self.execute_command({"name": "power", "value": 1})

    async def disable_power(self):
        """Set the power status to off."""
        await self.execute_command({"name": "power", "value": 0})

    async def enable_chrono_mode(self):
        """Enable the chrono mode."""
        await self.execute_command({"name": "chrono_mode", "value": True})

    async def disable_chrono_mode(self):
        """Disable the chono mode."""
        await self.execute_command({"name": "chrono_mode", "value": False})

    async def enable_airkare(self):
        """Enable airkare."""
        await self.execute_command({"name": "airkare_function", "value": 1})

    async def disable_airkare(self):
        """Disable airkare."""
        await self.execute_command({"name": "airkare_function", "value": 0})

    async def enable_relax(self):
        """Enable relax."""
        await self.execute_command({"name": "relax_mode", "value": True})

    async def disable_relax(self):
        """Disable relax."""
        await self.execute_command({"name": "relax_mode", "value": False})

    async def set_fan_speed(self, value, index=1):
        """Set the speed of fan 1."""
        await self.execute_command(
            {"name": "fan_" + str(index) + "_speed", "value": int(value)}
        )

    async def check(self):
        """Call check config."""
        await self.execute_command(
            {"name": "check", "value": False}, timeout=CHECK_TIMEOUT
        )

    async def get_token(self):
        """Return a valid token, reusing the shared provider when available."""
        if self._token_provider is not None:
            return await self._token_provider()
        return await self._hass.async_add_executor_job(
            edilkamin.sign_in, self._username, self._password
        )

    async def get_info(self):
        """Get the device information."""
        token = await self.get_token()
        return await edilkamin.device_info(token, self._mac_address)

    async def enable_standby_mode(self):
        """Set the standby mode."""
        if not await self.is_auto():
            raise NotInRightStateError

        await self.execute_command({"name": "standby_mode", "value": True})

    async def disable_standby_mode(self):
        """Set the standby mode."""
        if not await self.is_auto():
            raise NotInRightStateError

        await self.execute_command({"name": "standby_mode", "value": False})

    async def is_auto(self):
        """Check if the device is in auto mode."""
        parameters = (await self.get_info()).get("nvm", {}).get("user_parameters", {})
        if "is_auto" not in parameters:
            raise SettingsUnavailableError
        return parameters["is_auto"]

    async def enable_auto_mode(self):
        """Set the auto mode."""
        await self.execute_command({"name": "auto_mode", "value": True})

    async def disable_auto_mode(self):
        """Set the auto mode."""
        await self.execute_command({"name": "auto_mode", "value": False})

    async def set_manual_power_level(self, value: int):
        """Set the manual power level."""
        await self.execute_command({"name": "power_level", "value": value})

    async def execute_command(
        self,
        payload: dict,
        timeout: float = COMMAND_TIMEOUT,  # noqa: ASYNC109
    ) -> str:
        """Execute the command.

        Sent without edilkamin.mqtt_command, which gives up after 5 seconds.
        """
        token = await self.get_token()
        _LOGGER.debug("Execute command with payload = %s", payload)
        try:
            response = await get_async_client(self._hass).put(
                get_endpoint("mqtt/command"),
                json={"mac_address": format_mac(self._mac_address), **payload},
                headers=get_headers(token),
                timeout=timeout,
            )
        except httpx.TimeoutException as e:
            raise StoveNotRespondingError(payload["name"]) from e
        except httpx.RequestError as e:
            raise CloudUnreachableError(payload["name"]) from e
        if response.status_code == httpx.codes.GATEWAY_TIMEOUT:
            raise StoveNotRespondingError(payload["name"])
        if response.is_error:
            raise CommandRejectedError(payload["name"], response)
        return response.json()


class HttpError(Exception):
    """HTTP exception class with message text, and status code."""

    def __init__(self, message, text, status_code) -> None:
        """Initialize the class."""
        super().__init__(message)
        self.status_code = status_code
        self.text = text


class EdilkaminApiError(Exception):
    """Base class for exceptions in this module."""


class NotInRightStateError(EdilkaminApiError):
    """Exception raised when the device is not in the right state."""

    def __init__(self):
        super().__init__("Standby mode is only available from auto mode.")


class SettingsUnavailableError(EdilkaminApiError, HomeAssistantError):
    """Exception raised when the cloud response has no stove settings."""

    def __init__(self):
        super().__init__("The Edilkamin cloud did not return the stove settings.")


class StoveNotRespondingError(EdilkaminApiError, HomeAssistantError):
    """Exception raised when the stove does not answer in time."""

    def __init__(self, command: str):
        super().__init__(
            f"The stove did not answer the command {command} in time. "
            "Check its Wi-Fi connection."
        )


class CloudUnreachableError(EdilkaminApiError, HomeAssistantError):
    """Exception raised when the cloud cannot be reached."""

    def __init__(self, command: str):
        super().__init__(
            f"Could not reach the Edilkamin cloud for the command {command}."
        )


class CommandRejectedError(EdilkaminApiError, HomeAssistantError):
    """Exception raised when the cloud refuses a command, with its reason."""

    def __init__(self, command: str, response: httpx.Response):
        try:
            reason = response.json()
        except ValueError:
            reason = None
        if isinstance(reason, dict):
            # Skip the "error" key: it can contain account and device IDs
            reason = reason.get("serviceError") or reason.get("message")
        if isinstance(reason, str):
            # The cloud can echo the command, including the MAC address
            reason = re.sub(r"[0-9a-fA-F]{12,}", "<id>", reason)
        message = (
            f"The Edilkamin cloud rejected the command {command} "
            f"(HTTP {response.status_code}): {reason or 'no reason given'}"
        )
        if isinstance(reason, str) and reason.startswith("Old value not found: nvm"):
            message += ". The cloud has no stored settings for this stove."
        super().__init__(message)
