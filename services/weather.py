"""Fixed Open-Meteo endpoints and conservative location resolution."""
from datetime import datetime, timedelta, timezone
import json
import math
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2

GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
MAX_BYTES = 96 * 1024


class WeatherError(RuntimeError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def get_json(client, url, params, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WeatherError("weather_timeout", "Open-Meteo took too long.")
    try:
        with client.stream("GET", url, params=params, timeout=min(8, remaining)) as response:
            if response.status_code == 429:
                raise WeatherError("weather_quota", "Open-Meteo is rate limiting requests. Try again later.")
            response.raise_for_status()
            data = bytearray()
            for block in response.iter_bytes():
                if time.monotonic() >= deadline:
                    raise WeatherError("weather_timeout", "Open-Meteo took too long.")
                data.extend(block)
                if len(data) > MAX_BYTES:
                    raise WeatherError("weather_invalid", "Open-Meteo returned an oversized response.")
            body = json.loads(data)
            if not isinstance(body, dict) or body.get("error"):
                raise ValueError("Invalid weather payload")
            return body
    except httpx2.TimeoutException as error:
        raise WeatherError("weather_timeout", "Open-Meteo took too long. Try again.") from error
    except httpx2.HTTPError as error:
        raise WeatherError("weather_unavailable", "Could not reach Open-Meteo or it returned an error.") from error
    except (ValueError, RecursionError) as error:
        raise WeatherError("weather_invalid", "Open-Meteo returned invalid weather data.") from error


def field_text(item, key):
    value = item.get(key)
    return value[:100].encode("utf-8", errors="replace").decode("utf-8") if isinstance(value, str) else ""


def display(place):
    return ", ".join(dict.fromkeys(filter(None, [
        field_text(place, "name"), field_text(place, "admin1"), field_text(place, "country"),
    ])))


def resolve(body, location, region):
    items = body.get("results", [])
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise WeatherError("weather_invalid", "Open-Meteo returned invalid location data.")
    if region:
        items = [item for item in items if region.casefold() in
                 " ".join(field_text(item, key) for key in ("admin1", "admin2", "country")).casefold()]
    exact = [item for item in items if field_text(item, "name").casefold() == location.casefold()]
    matches = exact or items
    if not matches:
        raise WeatherError("place_not_found", "No matching location. Try a city and its region or country.")
    if len(matches) != 1:
        raise WeatherError("place_ambiguous", "Several places match. Ask which region or country the user means.",
                           candidates=[display(item) for item in matches[:5]])
    return matches[0]


def number(value, minimum, maximum):
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise ValueError("Invalid weather measurement")
    return value


def forecast(client, location, day="today", region=None, country_code=None, timeout=18, *, now=None):
    now = now or (lambda: datetime.now(timezone.utc))
    deadline = time.monotonic() + timeout
    params = {"name": location, "count": 10, "language": "en", "format": "json"}
    if country_code:
        params["countryCode"] = country_code
    place = resolve(get_json(client, GEOCODE, params, deadline), location, region)
    try:
        zone = ZoneInfo(place["timezone"])
        latitude = number(place["latitude"], -90, 90)
        longitude = number(place["longitude"], -180, 180)
        if not display(place):
            raise ValueError("Missing location")
    except (KeyError, ValueError, TypeError, ZoneInfoNotFoundError) as error:
        raise WeatherError("weather_invalid", "Open-Meteo returned an invalid location or timezone.") from error

    target = (now().astimezone(zone).date() + timedelta(days=day == "tomorrow")).isoformat()
    payload = get_json(client, FORECAST, {
        "latitude": latitude, "longitude": longitude, "timezone": zone.key,
        "start_date": target, "end_date": target, "temperature_unit": "celsius",
        "daily": "temperature_2m_min,temperature_2m_max,precipitation_probability_max",
    }, deadline)
    try:
        daily = payload["daily"]
        days, lows, highs = (daily[key] for key in ("time", "temperature_2m_min", "temperature_2m_max"))
        if any(not isinstance(series, list) for series in (days, lows, highs)) or len(days) != len(lows) or len(days) != len(highs):
            raise ValueError("Invalid daily measurements")
        index = days.index(target)
        low = number(lows[index], -100, 80)
        high = number(highs[index], low, 80)
        probabilities = daily.get("precipitation_probability_max")
        if probabilities is not None and (not isinstance(probabilities, list) or len(probabilities) != len(days)):
            raise ValueError("Invalid precipitation probabilities")
        chance = probabilities[index] if probabilities is not None else None
        if chance is not None:
            chance = number(chance, 0, 100)
    except (AttributeError, IndexError, KeyError, ValueError, TypeError) as error:
        raise WeatherError("weather_invalid", "Open-Meteo returned incomplete or invalid forecast data.") from error
    return {
        "location": display(place), "date": target, "timezone": zone.key,
        "temperature_min_c": low, "temperature_max_c": high, "precipitation_probability_max_pct": chance,
        "provider": "Open-Meteo", "retrieved_at_utc": now().astimezone(timezone.utc).isoformat(),
    }


def get_weather(arguments, timeout):
    with httpx2.Client(follow_redirects=False) as client:
        return forecast(client, **arguments, timeout=timeout)
