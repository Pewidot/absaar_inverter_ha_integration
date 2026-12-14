"""API client for Absaar Inverter."""

import logging

import requests

from .const import BASE_URL

_LOGGER = logging.getLogger(__name__)


class AbsaarError(Exception):
    """Base error for the Absaar cloud API."""


class AbsaarAuthError(AbsaarError):
    """The cloud answered, but rejected the username or password."""


class AbsaarConnectionError(AbsaarError):
    """The cloud could not be reached or sent an unusable response."""


class AbsaarAPI:
    """API client for Absaar EMS."""

    def __init__(self, username: str, password: str):
        """Initialize the API client."""
        self.username = username
        self.password = password
        self.token = None
        self.user_id = None

    def authenticate(self) -> None:
        """Log in and store the session token.

        Raises AbsaarAuthError when the server rejects the credentials (HTTP
        401/403, or an answer without a token) and AbsaarConnectionError for
        network errors, other error status codes and malformed responses.
        """
        url = f"{BASE_URL}/dn/userLogin"
        headers = {
            "User-Agent": "okhttp-okgo/jeasonlzy",
            "Content-Type": "application/json;charset=utf-8",
        }
        payload = {"username": self.username, "password": self.password}

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=10)
        except requests.exceptions.RequestException as err:
            raise AbsaarConnectionError(
                f"Cannot reach the Absaar cloud: {err}"
            ) from err

        if response.status_code in (401, 403):
            raise AbsaarAuthError(
                f"Absaar cloud rejected the login (HTTP {response.status_code})"
            )
        if response.status_code != 200:
            raise AbsaarConnectionError(
                f"Absaar cloud login returned HTTP {response.status_code}"
            )

        try:
            data = response.json()
        except ValueError as err:
            raise AbsaarConnectionError(
                "Absaar cloud login returned an invalid response"
            ) from err
        if not isinstance(data, dict):
            raise AbsaarConnectionError(
                "Absaar cloud login returned an invalid response"
            )

        if not data.get("token"):
            raise AbsaarAuthError(
                f"Absaar cloud rejected the login: {data.get('msg') or 'no token'}"
            )

        self.token = data["token"]
        self.user_id = data.get("userId")
        _LOGGER.debug("Successfully authenticated with Absaar API")

    def _request(self, url: str, payload: dict, use_json: bool = True) -> dict | None:
        """Make an authenticated API request, re-authenticating on 401.

        Login failures propagate as AbsaarAuthError / AbsaarConnectionError;
        a failed data request is logged and returns None.
        """
        if not self.token:
            self.authenticate()

        headers = {"Authorization": str(self.token)}
        kwargs = {"json": payload} if use_json else {"data": payload}

        try:
            response = requests.post(url, headers=headers, timeout=10, **kwargs)
            data = response.json()

            if response.status_code == 401 or data.get("code") == 401:
                _LOGGER.debug("Token expired, re-authenticating")
                self.authenticate()
                headers = {"Authorization": str(self.token)}
                response = requests.post(url, headers=headers, timeout=10, **kwargs)
                data = response.json()

            if response.status_code == 200 and data.get("code") == 200:
                return data
            # Logged by the coordinator if the whole update fails
            _LOGGER.debug("API request to %s failed: %s", url, data)
            return None
        except (requests.exceptions.RequestException, AttributeError) as e:
            _LOGGER.debug("Error during API request to %s: %s", url, e)
            return None

    def get_stations(self) -> dict | None:
        """Fetch station list."""
        url = f"{BASE_URL}/dn/power/station/listApp"
        payload = {"userId": str(self.user_id)}
        return self._request(url, payload, use_json=False)

    def get_collectors(self, power_id: str) -> dict | None:
        """Fetch collector list for a station."""
        url = f"{BASE_URL}/dn/power/collector/listByApp"
        payload = {"powerId": str(power_id)}
        return self._request(url, payload)

    def get_inverter_data(self, power_id: str, inverter_id: str) -> dict | None:
        """Fetch inverter data."""
        url = f"{BASE_URL}/dn/power/inverterData/inverterDatalist"
        payload = {"powerId": power_id, "inverterId": inverter_id}
        return self._request(url, payload)

    def fetch_all_data(self) -> dict:
        """Fetch all data from the API with fresh authentication.

        Raises AbsaarConnectionError when the answer is missing or malformed.
        """
        try:
            return self._fetch_all_data()
        except (KeyError, TypeError, AttributeError) as err:
            raise AbsaarConnectionError(
                f"Unexpected answer from the Absaar cloud: {err!r}"
            ) from err

    def _fetch_all_data(self) -> dict:
        """Fetch stations, collectors and inverter data."""
        # Re-authenticate every fetch cycle to ensure fresh token. A rejected
        # login raises AbsaarAuthError, which stops polling and starts reauth.
        self.authenticate()

        stations_data = self.get_stations()

        if not stations_data or "rows" not in stations_data:
            raise AbsaarConnectionError("No station data received from Absaar API")

        all_data = {"stations": []}

        for station in stations_data.get("rows", []):
            power_id = station["powerId"]
            station_info = {
                "power_id": power_id,
                "power_name": station["powerName"],
                "dailyPowerGeneration": station.get("dailyPowerGeneration", 0),
                "totalPowerGeneration": station.get("totalPowerGeneration", 0),
                "collectors": [],
            }

            collectors = self.get_collectors(power_id)
            if collectors and "rows" in collectors:
                for collector in collectors.get("rows", []):
                    inverter_id = collector["inverterId"]
                    inverter_data = self.get_inverter_data(power_id, inverter_id)

                    if (
                        inverter_data
                        and "rows" in inverter_data
                        and inverter_data["rows"]
                    ):
                        collector_info = {
                            "inverter_id": inverter_id,
                            "collector_name": collector.get("collectorName", "Unknown"),
                            "data": inverter_data["rows"][0],
                        }
                        station_info["collectors"].append(collector_info)

            all_data["stations"].append(station_info)

        return all_data
