import asyncio
from unittest.mock import patch

from backend.app import integrations


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url, params=None):
        self.calls.append((url, params))
        if url == integrations.PHOTON_SEARCH_URL:
            return FakeResponse({"features": []})
        if url == "https://geocoding-api.open-meteo.com/v1/search":
            return FakeResponse({
                "results": [{
                    "name": "Hassan",
                    "latitude": 13.0068,
                    "longitude": 76.0996,
                    "admin1": "Karnataka",
                    "admin2": "Hassan",
                    "country": "India",
                }]
            })
        raise AssertionError(f"Unexpected geocoding provider: {url}")


def test_location_search_uses_second_provider_when_photon_returns_no_matches():
    fake_client = FakeClient()
    with patch("backend.app.integrations.httpx.AsyncClient", return_value=fake_client):
        results = asyncio.run(integrations.search_location("Hassan"))

    assert len(results) == 1
    assert results[0]["village"] == "Hassan"
    assert results[0]["district"] == "Hassan"
    assert results[0]["state"] == "Karnataka"
    assert results[0]["latitude"] == 13.0068
    assert results[0]["longitude"] == 76.0996
    assert [call[0] for call in fake_client.calls] == [
        integrations.PHOTON_SEARCH_URL,
        "https://geocoding-api.open-meteo.com/v1/search",
    ]
