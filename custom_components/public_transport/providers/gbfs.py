"""Bike-share stations in GBFS, the open format of the bike-share operators (https://gbfs.org), versions 1 to 3.

`gbfs.json` lists the feeds of a system, by language before version 3; two of them are read:
- station_information: `station_id`, `name` (a list of translations in version 3), `lat`, `lon`, `capacity`;
- station_status: `num_bikes_available` (`num_vehicles_available` in version 3), `num_docks_available`,
  `is_installed` and `is_renting`, booleans or 0 / 1. Station ids are strings, or numbers in version 1 (Vélib').
Checked in Dec. 2026 against Vélib', Vélo'v, Vélhop, V'Lille, VélÔToulouse, Le Vélo (Bordeaux) and others.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .base import Mobility, ProviderAuthError, ProviderError, to_float

GetJson = Callable[[str], Awaitable[Any]]

# The stations themselves (names, places, capacities) hardly change: read again after this many seconds.
INFORMATION_REFRESH = 3600
LANGUAGES = ("fr", "en")
# "1024 - ROUVILLE", "02 - Parvis de la gare", "001-PRÉFECTURE": the operator's own number before the name ("8-Mai-1945"
# is a name).
NUMBER = re.compile(r"^(?:\d+\s+[-–]\s+|\d{3,}[-–])(?=\S)")


def _count(value: Any) -> int | None:
    number = to_float(value)
    return int(number) if number is not None and number >= 0 else None


def _name(value: Any) -> str:
    """A name, or its French (else first) translation."""
    if isinstance(value, list):
        texts = {str(v.get("language")): v.get("text") for v in value if isinstance(v, dict)}
        value = next((texts[lang] for lang in LANGUAGES if texts.get(lang)), next(iter(texts.values()), None))
    return NUMBER.sub("", str(value or "").strip())


def _feeds(document: Any) -> dict[str, str]:
    """URL by feed name, whatever the version."""
    data = document.get("data") if isinstance(document, dict) else None
    if not isinstance(data, dict):
        return {}
    if "feeds" not in data:
        data = next((data[lang] for lang in LANGUAGES if lang in data), next(iter(data.values()), None))
    feeds = data.get("feeds") if isinstance(data, dict) else None
    return {
        str(f["name"]): str(f["url"]) for f in feeds or [] if isinstance(f, dict) and f.get("name") and f.get("url")
    }


def _stations(document: Any) -> dict[str, dict[str, Any]]:
    data = document.get("data") if isinstance(document, dict) else None
    stations = data.get("stations") if isinstance(data, dict) else None
    if not isinstance(stations, list):
        raise ProviderError("Unexpected answer from the bike-share feed")
    return {str(s["station_id"]): s for s in stations if isinstance(s, dict) and s.get("station_id") is not None}


class GbfsSystem:
    """The stations of one bike-share system."""

    def __init__(self, url: str, get_json: GetJson) -> None:
        self.url = url
        self._get_json = get_json
        self._information: dict[str, dict[str, Any]] = {}
        self._status_url = ""
        self._read_at: float | None = None

    async def _get(self, url: str) -> Any:
        try:
            return await self._get_json(url)
        except ProviderAuthError as err:
            # These feeds take no key: a refusal says nothing about the key of the network.
            raise ProviderError(f"The bike-share feed refused the request: {url.split('?', 1)[0]}") from err

    async def stations(self) -> list[Mobility]:
        """Every station with its bikes and free docks now."""
        if self._read_at is None or time.monotonic() - self._read_at >= INFORMATION_REFRESH:
            feeds = _feeds(await self._get(self.url))
            if "station_information" not in feeds or "station_status" not in feeds:
                raise ProviderError("The bike-share feed lists no station")
            self._information = _stations(await self._get(feeds["station_information"]))
            self._status_url = feeds["station_status"]
            self._read_at = time.monotonic()
        status = _stations(await self._get(self._status_url))
        return [_station(key, info, status.get(key, {})) for key, info in self._information.items()]


def _station(key: str, info: dict[str, Any], status: dict[str, Any]) -> Mobility:
    bikes = status.get("num_bikes_available")
    return Mobility(
        id=key,
        kind="bike",
        name=_name(info.get("name")) or key,
        available=_count(status.get("num_vehicles_available") if bikes is None else bikes),
        docks=_count(status.get("num_docks_available")),
        capacity=_count(info.get("capacity")),
        open=bool(status.get("is_installed", True)) and bool(status.get("is_renting", True)),
        latitude=to_float(info.get("lat")),
        longitude=to_float(info.get("lon")),
    )
