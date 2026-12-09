from __future__ import annotations

import asyncio
import time

import httpx

MET_WEATHER_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
PHOTON_SEARCH_URL = "https://photon.komoot.io/api/"
PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse/"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
HTTP_TIMEOUT = httpx.Timeout(12.0, connect=6.0)
WEATHER_CACHE_TTL_SECONDS = 3 * 60 * 60
_WEATHER_CACHE: dict[tuple[float, float], tuple[float, dict]] = {}
REQUEST_HEADERS = {
    "User-Agent": "AgricultureThreatFusion/1.0 (+https://github.com/1nt24cb035prajwal-lab/agriculturethreat)",
    "Accept": "application/geo+json, application/json",
}


class ProviderUnavailable(Exception):
    pass


def _weather_code_description(code: int) -> str:
    if code == 0:
        return "Clear sky"
    if code in {1, 2, 3}:
        return "Mainly clear to overcast"
    if code in {45, 48}:
        return "Fog"
    if code in {51, 53, 55, 56, 57}:
        return "Drizzle"
    if code in {61, 63, 65, 66, 67, 80, 81, 82}:
        return "Rain"
    if code in {71, 73, 75, 77, 85, 86}:
        return "Snow"
    if code in {95, 96, 99}:
        return "Thunderstorm"
    return "Unknown conditions"


def analyze_weather_threats(weather: dict) -> list[dict]:
    current = weather.get("current") or {}
    forecast = weather.get("forecast") or []
    alerts = []

    if current.get("condition") == "Thunderstorm":
        alerts.append({
            "type": "thunderstorm",
            "severity": "high",
            "title": "Thunderstorm conditions",
            "detail": "A thunderstorm is reported at the farm location. Follow local warnings and avoid exposed field work.",
        })

    wind_speed = current.get("windSpeedKph")
    if isinstance(wind_speed, (int, float)) and wind_speed >= 60:
        alerts.append({
            "type": "strong_wind",
            "severity": "high",
            "title": "Very strong wind",
            "detail": f"Current wind is {wind_speed} km/h. Secure light structures and check exposed crops.",
        })
    elif isinstance(wind_speed, (int, float)) and wind_speed >= 40:
        alerts.append({
            "type": "strong_wind",
            "severity": "medium",
            "title": "Strong wind",
            "detail": f"Current wind is {wind_speed} km/h. Monitor tall or exposed crops.",
        })

    temperatures = [
        day.get("temperatureMaxC")
        for day in forecast
        if isinstance(day.get("temperatureMaxC"), (int, float))
    ]
    max_temperature = max(temperatures, default=None)
    if max_temperature is not None and max_temperature >= 40:
        alerts.append({
            "type": "heat",
            "severity": "high",
            "title": "Very high temperature forecast",
            "detail": f"A forecast high of {max_temperature}°C may increase crop heat stress. Check irrigation and local advisories.",
        })
    elif max_temperature is not None and max_temperature >= 35:
        alerts.append({
            "type": "heat",
            "severity": "medium",
            "title": "High temperature forecast",
            "detail": f"A forecast high of {max_temperature}°C may increase crop heat stress. Monitor soil moisture.",
        })

    minimum_temperatures = [
        day.get("temperatureMinC")
        for day in forecast
        if isinstance(day.get("temperatureMinC"), (int, float))
    ]
    min_temperature = min(minimum_temperatures, default=None)
    if min_temperature is not None and min_temperature <= 0:
        alerts.append({
            "type": "cold",
            "severity": "high",
            "title": "Freezing temperature forecast",
            "detail": f"A forecast low of {min_temperature}°C may damage sensitive crops. Check local crop-protection guidance.",
        })
    elif min_temperature is not None and min_temperature <= 3:
        alerts.append({
            "type": "cold",
            "severity": "medium",
            "title": "Low temperature forecast",
            "detail": f"A forecast low of {min_temperature}°C may affect sensitive crops. Monitor local conditions.",
        })

    heavy_rain_days = [
        day for day in forecast
        if isinstance(day.get("rainProbabilityPercent"), (int, float))
        and isinstance(day.get("rainfallMm"), (int, float))
        and day["rainProbabilityPercent"] >= 70
        and day["rainfallMm"] >= 50
    ]
    if heavy_rain_days:
        day = max(heavy_rain_days, key=lambda item: item["rainfallMm"])
        alerts.append({
            "type": "heavy_rain",
            "severity": "high",
            "title": "Heavy rain forecast",
            "detail": f"{day['rainfallMm']} mm of rain is forecast for {day.get('date', 'an upcoming day')} with a {day['rainProbabilityPercent']}% chance. Check drainage and local warnings.",
        })
    else:
        rain_days = [
            day for day in forecast
            if isinstance(day.get("rainProbabilityPercent"), (int, float))
            and isinstance(day.get("rainfallMm"), (int, float))
            and day["rainProbabilityPercent"] >= 60
            and day["rainfallMm"] >= 25
        ]
        if rain_days:
            day = max(rain_days, key=lambda item: item["rainfallMm"])
            alerts.append({
                "type": "rain",
                "severity": "medium",
                "title": "Rain forecast",
                "detail": f"{day['rainfallMm']} mm of rain is forecast for {day.get('date', 'an upcoming day')} with a {day['rainProbabilityPercent']}% chance. Plan field work accordingly.",
            })

    return alerts


def _hargreaves_et0(latitude: float, day_of_year: int, t_min: float, t_max: float) -> float | None:
    """Approximate reference ET (mm/day); clearly an estimate, not measured FAO-56 ET0."""
    import math
    mean_temp = (t_min + t_max) / 2
    if t_max <= t_min or mean_temp <= -17.8:
        return None
    lat = math.radians(max(-89.9, min(89.9, latitude)))
    inverse_distance = 1 + 0.033 * math.cos(2 * math.pi * day_of_year / 365)
    declination = 0.409 * math.sin(2 * math.pi * day_of_year / 365 - 1.39)
    sunset_angle = math.acos(max(-1.0, min(1.0, -math.tan(lat) * math.tan(declination))))
    solar_angle = sunset_angle * math.sin(lat) * math.sin(declination) + math.cos(lat) * math.cos(declination) * math.sin(sunset_angle)
    radiation = (24 * 60 / math.pi) * 0.0820 * inverse_distance * solar_angle
    return max(0.0, 0.0023 * (mean_temp + 17.8) * math.sqrt(t_max - t_min) * radiation)


async def fetch_weather(latitude: float, longitude: float) -> dict:
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ProviderUnavailable("The saved farm coordinates are invalid. Update the farm location and try again.")

    cache_key = (round(latitude, 4), round(longitude, 4))
    cached = _WEATHER_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < WEATHER_CACHE_TTL_SECONDS:
        return cached[1]
    params = {"lat": cache_key[0], "lon": cache_key[1]}
    payload = None
    last_error = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=REQUEST_HEADERS) as client:
        for attempt in range(3):
            try:
                response = await client.get(MET_WEATHER_URL, params=params)
                response.raise_for_status()
                payload = response.json()
                break
            except httpx.HTTPStatusError as exc:
                last_error = exc
                if exc.response.status_code not in {408, 429} and exc.response.status_code < 500:
                    raise ProviderUnavailable(
                        f"MET Norway weather service rejected the request (HTTP {exc.response.status_code})."
                    ) from exc
            except (httpx.TimeoutException, httpx.RequestError, ValueError) as exc:
                last_error = exc
            if attempt < 2:
                await asyncio.sleep(attempt + 1)

    if not isinstance(payload, dict):
        reason = "timed out" if isinstance(last_error, httpx.TimeoutException) else "could not be reached"
        raise ProviderUnavailable(f"Weather service {reason} after 3 attempts. Please refresh in a minute.") from last_error

    series = (payload.get("properties") or {}).get("timeseries") or []
    if not series:
        raise ProviderUnavailable("MET Norway did not return forecast data for this farm location.")

    from datetime import datetime, timezone
    daily: dict[str, dict] = {}
    current = None
    now = datetime.now(timezone.utc)
    for point in series:
        try:
            timestamp = datetime.fromisoformat(point["time"].replace("Z", "+00:00"))
            details = ((point.get("data") or {}).get("instant") or {}).get("details") or {}
            temperature = details.get("air_temperature")
            if temperature is None:
                continue
            if current is None or abs((timestamp - now).total_seconds()) < abs((datetime.fromisoformat(current["time"].replace("Z", "+00:00")) - now).total_seconds()):
                current = {"time": point["time"], "details": details, "data": point.get("data") or {}}
            day_key = timestamp.date().isoformat()
            bucket = daily.setdefault(day_key, {"date": day_key, "temps": [], "rainfallMm": 0.0, "rainProbabilityPercent": None, "condition": "Unknown conditions"})
            bucket["temps"].append(float(temperature))
            symbol = (
                (((point.get("data") or {}).get("next_1_hours") or {}).get("summary") or {}).get("symbol_code")
                or (((point.get("data") or {}).get("next_6_hours") or {}).get("summary") or {}).get("symbol_code")
                or ""
            ).lower()
            if "thunder" in symbol:
                bucket["condition"] = "Thunderstorm"
            elif "snow" in symbol or "sleet" in symbol:
                bucket["condition"] = "Snow"
            elif "rain" in symbol or "shower" in symbol:
                bucket["condition"] = "Rain"
            elif "fog" in symbol:
                bucket["condition"] = "Fog"
            elif "cloud" in symbol or "overcast" in symbol:
                bucket["condition"] = "Cloudy"
            elif "clear" in symbol or "fair" in symbol:
                bucket["condition"] = "Clear sky"
            next_hour = (point.get("data") or {}).get("next_1_hours") or {}
            next_six = (point.get("data") or {}).get("next_6_hours") or {}
            precipitation = (next_hour.get("details") or {}).get("precipitation_amount")
            if precipitation is None:
                precipitation = (next_six.get("details") or {}).get("precipitation_amount", 0)
                # Six-hour totals are distributed across their six forecast hours.
                bucket["rainfallMm"] += float(precipitation or 0) / 6
            else:
                bucket["rainfallMm"] += float(precipitation or 0)
            probability = (next_hour.get("details") or {}).get("probability_of_precipitation")
            if probability is None:
                probability = (next_six.get("details") or {}).get("probability_of_precipitation")
            if probability is not None:
                old = bucket["rainProbabilityPercent"]
                bucket["rainProbabilityPercent"] = max(float(probability), old or 0)
        except (KeyError, TypeError, ValueError):
            continue

    if current is None or not daily:
        raise ProviderUnavailable("MET Norway returned incomplete weather data. Please try again later.")

    current_details = current["details"]
    current_data = current["data"]
    current_symbol = (
        ((current_data.get("next_1_hours") or {}).get("summary") or {}).get("symbol_code")
        or ((current_data.get("next_6_hours") or {}).get("summary") or {}).get("symbol_code")
        or ""
    ).lower()
    if "thunder" in current_symbol:
        condition = "Thunderstorm"
    elif "snow" in current_symbol or "sleet" in current_symbol:
        condition = "Snow"
    elif "rain" in current_symbol or "shower" in current_symbol:
        condition = "Rain"
    elif "fog" in current_symbol:
        condition = "Fog"
    elif "cloud" in current_symbol or "overcast" in current_symbol:
        condition = "Cloudy"
    else:
        condition = "Clear sky"

    forecast = []
    for date_key in sorted(daily)[:7]:
        bucket = daily[date_key]
        temps = bucket["temps"]
        if not temps:
            continue
        from datetime import date
        day_number = date.fromisoformat(date_key).timetuple().tm_yday
        low, high = min(temps), max(temps)
        forecast.append({
            "date": date_key,
            "condition": bucket["condition"],
            "temperatureMaxC": round(high, 1),
            "temperatureMinC": round(low, 1),
            "rainProbabilityPercent": round(bucket["rainProbabilityPercent"] or 0),
            "rainfallMm": round(bucket["rainfallMm"], 1),
            "referenceEvapotranspirationMm": _hargreaves_et0(latitude, day_number, low, high),
        })

    if not forecast:
        raise ProviderUnavailable("MET Norway did not return any daily forecast values.")
    observed_at = current["time"]
    result = {
        "source": "MET Norway",
        "sourceUrl": "https://api.met.no/weatherapi/locationforecast/2.0/documentation",
        "timezone": "UTC",
        "coordinates": {"latitude": latitude, "longitude": longitude},
        "current": {
            "temperatureC": current_details.get("air_temperature"),
            "feelsLikeC": current_details.get("apparent_air_temperature"),
            "humidityPercent": current_details.get("relative_humidity"),
            "rainfallMm": (current_data.get("next_1_hours") or {}).get("details", {}).get("precipitation_amount", 0),
            "windSpeedKph": round(float(current_details.get("wind_speed") or 0) * 3.6, 1),
            "cloudCoverPercent": current_details.get("cloud_area_fraction"),
            "condition": condition,
            "observedAt": observed_at,
        },
        "forecast": forecast,
        "retrievedAt": observed_at,
        "demoMode": False,
        "notice": "Weather forecast from MET Norway. Reference evapotranspiration is an approximate Hargreaves estimate for irrigation planning.",
    }
    _WEATHER_CACHE[cache_key] = (time.monotonic(), result)
    return result


async def reverse_geocode(latitude: float, longitude: float) -> dict:
    params = {"lat": latitude, "lon": longitude}
    payload = None
    source = "Photon / OpenStreetMap"
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=REQUEST_HEADERS) as client:
            response = await client.get(PHOTON_REVERSE_URL, params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=REQUEST_HEADERS) as client:
                response = await client.get(NOMINATIM_REVERSE_URL, params={"lat": latitude, "lon": longitude, "format": "jsonv2", "addressdetails": 1, "zoom": 18})
                response.raise_for_status()
                nominatim = response.json()
                address = nominatim.get("address") or {}
                return {
                    "displayName": nominatim.get("display_name", ""),
                    "village": address.get("village") or address.get("hamlet") or address.get("town") or address.get("suburb") or "",
                    "taluk": address.get("county") or address.get("municipality") or address.get("subdistrict") or "",
                    "district": address.get("state_district") or address.get("district") or "",
                    "state": address.get("state") or "",
                    "country": address.get("country") or "",
                    "coordinates": {"latitude": latitude, "longitude": longitude},
                    "source": "OpenStreetMap Nominatim fallback",
                    "demoMode": False,
                }
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderUnavailable("Location identification is temporarily unavailable. You can still save the selected map coordinates.") from exc

    features = (payload or {}).get("features") or []
    if not features:
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=REQUEST_HEADERS) as client:
                response = await client.get(NOMINATIM_REVERSE_URL, params={"lat": latitude, "lon": longitude, "format": "jsonv2", "addressdetails": 1, "zoom": 18})
                response.raise_for_status()
                nominatim = response.json()
                address = nominatim.get("address") or {}
                return {
                    "displayName": nominatim.get("display_name", ""),
                    "village": address.get("village") or address.get("hamlet") or address.get("town") or address.get("suburb") or "",
                    "taluk": address.get("county") or address.get("municipality") or address.get("subdistrict") or "",
                    "district": address.get("state_district") or address.get("district") or "",
                    "state": address.get("state") or "",
                    "country": address.get("country") or "",
                    "coordinates": {"latitude": latitude, "longitude": longitude},
                    "source": "OpenStreetMap Nominatim fallback",
                    "demoMode": False,
                }
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderUnavailable("Location identification is temporarily unavailable. You can still save the selected map coordinates.") from exc
    feature = features[0]
    props = feature.get("properties") or {}
    coordinates = (feature.get("geometry") or {}).get("coordinates") or [longitude, latitude]
    return {
        "displayName": props.get("name") or props.get("city") or props.get("county") or "Selected map location",
        "village": props.get("locality") or props.get("district") or props.get("city") or "",
        "taluk": props.get("county") or "",
        "district": props.get("county") or props.get("state") or "",
        "state": props.get("state") or "",
        "country": props.get("country") or "",
        "coordinates": {"latitude": float(coordinates[1]), "longitude": float(coordinates[0])},
        "source": source,
        "demoMode": False,
    }


async def search_location(query: str) -> list[dict]:
    """Search a place using independent providers so one outage does not break the map."""
    failures = []
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=REQUEST_HEADERS) as client:
        # Photon (OpenStreetMap) is tried first.
        try:
            response = await client.get(
                PHOTON_SEARCH_URL,
                params={"q": query, "limit": 5, "lang": "en"},
            )
            response.raise_for_status()
            payload = response.json()
            results = []
            for feature in (payload.get("features") or []):
                props = feature.get("properties") or {}
                coords = (feature.get("geometry") or {}).get("coordinates") or []
                if len(coords) < 2:
                    continue
                name = props.get("name") or props.get("city") or props.get("county") or query
                results.append({
                    "displayName": ", ".join(str(value) for value in (
                        name, props.get("district"), props.get("county"),
                        props.get("state"), props.get("country")
                    ) if value),
                    "latitude": float(coords[1]),
                    "longitude": float(coords[0]),
                    "village": props.get("locality") or props.get("name") or props.get("city") or "",
                    "district": props.get("district") or props.get("county") or "",
                    "state": props.get("state") or "",
                })
            if results:
                return results
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            failures.append(f"Photon: {exc}")

        # Open-Meteo's free geocoding endpoint is an independent fallback;
        # this is only for place lookup, not for weather forecasts.
        try:
            response = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": query, "count": 5, "language": "en", "format": "json"},
            )
            response.raise_for_status()
            payload = response.json()
            results = []
            for item in (payload.get("results") or []):
                results.append({
                    "displayName": ", ".join(str(value) for value in (
                        item.get("name"), item.get("admin2"), item.get("admin1"), item.get("country")
                    ) if value),
                    "latitude": float(item["latitude"]),
                    "longitude": float(item["longitude"]),
                    "village": item.get("name") or "",
                    "district": item.get("admin2") or item.get("admin1") or "",
                    "state": item.get("admin1") or "",
                })
            if results:
                return results
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            failures.append(f"Open-Meteo geocoding: {exc}")

        # Nominatim is the final OpenStreetMap fallback.
        try:
            response = await client.get(
                NOMINATIM_SEARCH_URL,
                params={"q": query, "format": "jsonv2", "addressdetails": 1, "limit": 5},
            )
            response.raise_for_status()
            payload = response.json()
            results = []
            for item in (payload or []):
                address = item.get("address") or {}
                results.append({
                    "displayName": item.get("display_name", ""),
                    "latitude": float(item["lat"]),
                    "longitude": float(item["lon"]),
                    "village": address.get("village") or address.get("hamlet") or address.get("town") or address.get("suburb") or "",
                    "district": address.get("state_district") or address.get("district") or "",
                    "state": address.get("state") or "",
                })
            if results:
                return results
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            failures.append(f"Nominatim: {exc}")

    if failures:
        raise ProviderUnavailable(
            "All place-search services are temporarily unavailable. You can still select the farm point directly on the map."
        )
    return []
