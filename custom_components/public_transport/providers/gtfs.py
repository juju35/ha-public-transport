"""Any network publishing a GTFS timetable and a GTFS-RT feed, found in the national catalogue (transport.data.gouv.fr).

The French national access point (Point d'Accès National) lists the open transit data of every network
(https://transport.data.gouv.fr/api/datasets). A network is offered here when its dataset has a GTFS resource and a
GTFS-RT resource: hundreds of networks, big and small (Toulouse, Bordeaux, Montpellier, Nantes, Lille, Brest…).

- The GTFS zip is downloaded once a day (conditional request) into `.storage/public_transport/` and read in the
  executor: stops for the search, routes for the lines, and the timetable of the followed stops only.
- Departures are the timetable of the followed stops, corrected by the GTFS-RT trip updates (times or delays,
  propagated to the following stops as the specification says; cancelled trips and skipped stops dropped).
- Alerts come from the GTFS-RT service alerts, when the network publishes them.
- Bikes come from the bike-share systems (GBFS) that the catalogue lists for the same area.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.helpers.json import json_bytes
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JSON_DECODE_EXCEPTIONS, json_loads

from .base import (
    Alert,
    Departure,
    Line,
    Mobility,
    Provider,
    ProviderError,
    ProviderRateLimitError,
    Stop,
    by_level,
    fold,
    tidy_name,
)
from .gbfs import GbfsSystem
from .gtfs_rt import STOP_NO_DATA, STOP_SKIPPED, TRIP_CANCELED, DecodeError, Feed, TripUpdate, parse_feed

_LOGGER = logging.getLogger(__name__)

CATALOG_URL = "https://transport.data.gouv.fr/api/datasets"
BIKE_SLUG = re.compile(r"velo|vls|bike")
# A feed of a bike-share system rather than its index (gbfs.json).
GBFS_PART = re.compile(r"/(?:station|system|vehicle|geofencing|free_bike|gbfs_versions)[a-z_]*(?:\.json)?(?:\?|$)")
# Bike-share systems that the catalogue does not list, by area: Nantes Métropole.
BIKES_OUTSIDE_CATALOG = {
    ("epci", "244400404"): "https://api.cyclocity.fr/contracts/nantes/gbfs/v3/gbfs.json",
}
TIMEOUT = aiohttp.ClientTimeout(total=30)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=600, sock_read=120)
STATIC_REFRESH = timedelta(hours=24)
# Well above the national timetables: past these, the file is not a timetable, or would fill the disk.
MAX_ZIP_BYTES = 512 * 1024 * 1024
MAX_UNZIPPED_BYTES = 8 * 1024 * 1024 * 1024
# Departures looked for this far ahead, at most this many per stop.
HORIZON = timedelta(hours=3)
# When nothing runs within HORIZON (typically overnight), look this far to keep the next departures.
LOOKAHEAD = timedelta(hours=24)
PER_STOP = 30
# A departure a few minutes late is still worth listing when the real-time feed fails.
PAST = timedelta(minutes=2)
HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")
# GTFS route types (basic and extended) as the integration's modes.
ROUTE_MODES = {0: "tram", 1: "metro", 2: "train", 3: "bus", 4: "ferry", 5: "tram", 6: "cable", 7: "funicular"}
EXTENDED_MODES = ((100, 200, "train"), (200, 300, "bus"), (400, 500, "metro"), (700, 800, "bus"), (900, 1000, "tram"))
MODE_ORDER = ("metro", "tram", "train", "bus", "cable", "funicular", "ferry")


def _mode(route_type: str | None) -> str:
    try:
        value = int(route_type or 3)
    except ValueError:
        return "bus"
    if value in ROUTE_MODES:
        return ROUTE_MODES[value]
    return next((mode for low, high, mode in EXTENDED_MODES if low <= value < high), "bus")


def _color(value: str | None) -> str | None:
    match = HEX.match((value or "").strip())
    return f"#{match.group(1).lower()}" if match else None


def _seconds(value: str) -> int | None:
    """A GTFS time (HH:MM:SS, hours may pass 24) in seconds after the service day's noon minus 12 h."""
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        hours, minutes, seconds = (int(p) for p in parts)
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def _is_timetable(path: Path) -> bool:
    """Whether the file is a zip of a plausible size once unpacked (zipfile never reads past the sizes it lists)."""
    try:
        with zipfile.ZipFile(path) as archive:
            return sum(member.file_size for member in archive.infolist()) <= MAX_UNZIPPED_BYTES
    except (OSError, zipfile.BadZipFile):
        return False


def _rows(archive: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    """Rows of a GTFS file (a missing optional file has none); BOM and stray spaces in headers removed."""
    member = next((n for n in archive.namelist() if n.rsplit("/", 1)[-1] == name), None)
    if member is None:
        return
    with archive.open(member) as raw:
        reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline=""))
        header = [h.strip() for h in next(reader, [])]
        for row in reader:
            yield dict(zip(header, (v.strip() for v in row), strict=False))


@dataclass(slots=True)
class Timetable:
    """The scheduled passages at some stops: (seconds, trip id, stop sequence) by stop id, sorted by time."""

    stop_ids: frozenset[str]
    passages: dict[str, list[tuple[int, str, int]]] = field(default_factory=dict)


@dataclass(slots=True)
class GtfsStatic:
    """What the integration keeps of a GTFS zip (the timetable of the followed stops is read apart)."""

    path: Path
    timezone: str = "Europe/Paris"
    stops: dict[str, tuple[str, float | None, float | None, str]] = field(default_factory=dict)
    lines: dict[str, Line] = field(default_factory=dict)
    trips: dict[str, tuple[str, str, str, int | None, str | None]] = field(
        default_factory=dict
    )  # route, service, headsign, dir, number
    calendar: dict[str, tuple[set[int], date, date]] = field(default_factory=dict)
    exceptions: dict[str, dict[date, bool]] = field(default_factory=dict)
    stop_routes: dict[str, set[str]] = field(default_factory=dict)
    stop_headsigns: dict[str, set[str]] = field(default_factory=dict)
    timetable: Timetable | None = None

    @classmethod
    def load(cls, path: Path, stop_ids: frozenset[str] = frozenset()) -> GtfsStatic:
        """Read stops, routes, trips, calendars, which routes serve which stop and the timetable of `stop_ids`, in
        one pass over stop_times (the biggest file by far: millions of rows for a national network)."""
        static = cls(path=path)
        try:
            with zipfile.ZipFile(path) as archive:
                static._read(archive, stop_ids)
        except (OSError, zipfile.BadZipFile, csv.Error, KeyError) as err:
            raise ProviderError(f"Invalid GTFS file: {err}") from err
        return static

    def _read(self, archive: zipfile.ZipFile, stop_ids: frozenset[str]) -> None:
        self.timezone = next((r.get("agency_timezone") or "" for r in _rows(archive, "agency.txt")), "") or (
            "Europe/Paris"
        )
        for row in _rows(archive, "stops.txt"):
            if row.get("stop_id") and row.get("location_type", "0") in ("", "0"):
                self.stops[row["stop_id"]] = (
                    row.get("stop_name") or row["stop_id"],
                    _float(row.get("stop_lat")),
                    _float(row.get("stop_lon")),
                    row.get("parent_station", ""),
                )
        for row in _rows(archive, "routes.txt"):
            if row.get("route_id"):
                self.lines[row["route_id"]] = Line(
                    id=row["route_id"],
                    short_name=row.get("route_short_name") or row.get("route_long_name") or row["route_id"],
                    long_name=(row.get("route_long_name") or None) if row.get("route_short_name") else None,
                    color=_color(row.get("route_color")),
                    text_color=_color(row.get("route_text_color")),
                    mode=_mode(row.get("route_type")),
                )
        for row in _rows(archive, "trips.txt"):
            if row.get("trip_id"):
                direction = row.get("direction_id", "")
                self.trips[row["trip_id"]] = (
                    row.get("route_id", ""),
                    row.get("service_id", ""),
                    row.get("trip_headsign", ""),
                    int(direction) if direction.isdigit() else None,
                    row.get("trip_short_name", "").strip() or None,
                )
        for row in _rows(archive, "calendar.txt"):
            days = {i for i, day in enumerate(WEEKDAYS) if row.get(day) == "1"}
            start, end = _date(row.get("start_date")), _date(row.get("end_date"))
            if row.get("service_id") and start and end:
                self.calendar[row["service_id"]] = (days, start, end)
        for row in _rows(archive, "calendar_dates.txt"):
            day = _date(row.get("date"))
            if row.get("service_id") and day:
                self.exceptions.setdefault(row["service_id"], {})[day] = row.get("exception_type") == "1"
        last: dict[str, tuple[int, str]] = {}
        stop_trips: dict[str, list[str]] = {}
        timetable = Timetable(stop_ids=stop_ids) if stop_ids else None
        for row in _rows(archive, "stop_times.txt"):
            trip = self.trips.get(row.get("trip_id", ""))
            stop_id = row.get("stop_id", "")
            if trip is None or not stop_id:
                continue
            if timetable is not None and stop_id in stop_ids:
                _add_passage(timetable, row)
            self.stop_routes.setdefault(stop_id, set()).add(trip[0])
            # Keep a bounded sample of the trips calling here; their destinations are
            # resolved below, once the headsigns are readable.
            serving = stop_trips.setdefault(stop_id, [])
            if len(serving) < 24:
                serving.append(row["trip_id"])
            sequence = _int(row.get("stop_sequence"))
            previous = last.get(row["trip_id"])
            if previous is None or sequence > previous[0]:
                last[row["trip_id"]] = (sequence, stop_id)
        # Trips with no usable headsign (empty, or a bare train number like the SNCF
        # TGV feeds expose) go to their last stop, which is a real place name.
        for trip_id, (_, stop_id) in last.items():
            route, service, headsign, direction, number = self.trips[trip_id]
            if _unhelpful(headsign) and stop_id in self.stops:
                # A bare-number headsign (SNCF TGV) is the train number: keep it before the place name hides it.
                keep = number or (headsign.strip() if headsign.strip().isdigit() else None)
                self.trips[trip_id] = (route, service, self.stops[stop_id][0], direction, keep)
        # The destinations offered at each stop, taken from the finalised headsigns so the
        # config form shows place names rather than train numbers.
        for stop_id, trip_ids in stop_trips.items():
            own = self.stops[stop_id][0] if stop_id in self.stops else ""
            heads = self.stop_headsigns.setdefault(stop_id, set())
            for trip_id in trip_ids:
                headsign = self.trips[trip_id][2]
                if headsign and headsign != own:
                    heads.add(headsign)
                if len(heads) >= 6:
                    break
        if timetable is not None:
            for items in timetable.passages.values():
                items.sort()
            self.timetable = timetable

    def read_timetable(self, stop_ids: frozenset[str]) -> Timetable:
        """The scheduled passages at these stops (a second pass over stop_times, kept until the stops change)."""
        timetable = Timetable(stop_ids=stop_ids)
        try:
            with zipfile.ZipFile(self.path) as archive:
                for row in _rows(archive, "stop_times.txt"):
                    if row.get("stop_id", "") in stop_ids and row.get("trip_id") in self.trips:
                        _add_passage(timetable, row)
        except (OSError, zipfile.BadZipFile, csv.Error) as err:
            raise ProviderError(f"Invalid GTFS file: {err}") from err
        for items in timetable.passages.values():
            items.sort()
        return timetable

    def runs(self, service_id: str, day: date) -> bool:
        exception = self.exceptions.get(service_id, {}).get(day)
        if exception is not None:
            return exception
        days, start, end = self.calendar.get(service_id, (set(), date.max, date.min))
        return start <= day <= end and day.weekday() in days

    def mode_of(self, stop_id: str) -> str:
        modes = {self.lines[r].mode for r in self.stop_routes.get(stop_id, ()) if r in self.lines}
        return next((m for m in MODE_ORDER if m in modes), "bus")


def _add_passage(timetable: Timetable, row: dict[str, str]) -> None:
    """A stop_times row of a followed stop into the timetable (its trip known)."""
    # Drop-off only (pickup_type 1) is no departure for someone waiting at the stop.
    if row.get("pickup_type") == "1":
        return
    seconds = _seconds(row.get("departure_time") or row.get("arrival_time") or "")
    if seconds is not None:
        timetable.passages.setdefault(row["stop_id"], []).append(
            (seconds, row["trip_id"], _int(row.get("stop_sequence")))
        )


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def _date(value: str | None) -> date | None:
    try:
        return datetime.strptime(value or "", "%Y%m%d").date()
    except ValueError:
        return None


# One parsed GTFS per file, shared by the config flow and the coordinator of the network, keyed by (mtime, size).
_STATIC: dict[Path, tuple[tuple[float, int], GtfsStatic]] = {}
# One reader per file: the stops of a network set up together wait for the same reading instead of each doing it.
_LOCKS: dict[Path, asyncio.Lock] = {}
# What a parsed GTFS kept on disk is: bumped whenever GtfsStatic changes shape, so an older one is read again.
# 2: plain JSON (`<slug>.cache.json`) instead of a pickle (`<slug>.cache`, deleted when found).
CACHE_VERSION = 2
CACHE_SUFFIX = ".cache.json"


@dataclass(frozen=True, slots=True)
class GtfsNetwork:
    """A dataset of the catalogue with a GTFS and a GTFS-RT feed."""

    id: str
    name: str
    area: str
    gtfs_url: str
    realtime_urls: tuple[str, ...]
    alerts_urls: tuple[str, ...] = ()
    # GBFS feeds of the bike-share systems of the same area; None on an entry added before they were looked up.
    bikes_urls: tuple[str, ...] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "area": self.area,
            "gtfs_url": self.gtfs_url,
            "realtime_urls": list(self.realtime_urls),
            "alerts_urls": list(self.alerts_urls),
            **({} if self.bikes_urls is None else {"bikes_urls": list(self.bikes_urls)}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GtfsNetwork:
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            area=str(data.get("area") or ""),
            gtfs_url=str(data["gtfs_url"]),
            realtime_urls=tuple(data.get("realtime_urls") or ()),
            alerts_urls=tuple(data.get("alerts_urls") or ()),
            bikes_urls=None if data.get("bikes_urls") is None else tuple(data["bikes_urls"]),
        )

    @property
    def label(self) -> str:
        return f"{self.name} — {self.area}" if self.area and fold(self.area) not in fold(self.name) else self.name


def catalog_networks(datasets: Iterable[Any]) -> list[GtfsNetwork]:
    """Datasets of the catalogue that have both a GTFS file and a GTFS-RT feed with trip updates."""
    networks: list[GtfsNetwork] = []
    datasets = list(datasets)
    bikes = _bike_feeds(datasets)
    for dataset in datasets:
        if not isinstance(dataset, dict) or dataset.get("type") not in (None, "public-transit"):
            continue
        resources = [r for r in dataset.get("resources") or [] if isinstance(r, dict) and r.get("url")]
        gtfs = sorted(
            (r for r in resources if str(r.get("format", "")).lower() == "gtfs" and r.get("is_available", True)),
            key=lambda r: str(r.get("updated") or ""),
            reverse=True,
        )
        realtime = [r for r in resources if str(r.get("format", "")).lower() == "gtfs-rt"]
        trip_updates = [r for r in realtime if _has(r, "trip_updates") or not r.get("features")]
        if not gtfs or not trip_updates:
            continue
        alerts = [r for r in realtime if _has(r, "service_alerts")]
        areas = [str(a.get("nom")) for a in dataset.get("covered_area") or [] if isinstance(a, dict) and a.get("nom")]
        networks.append(
            GtfsNetwork(
                id=str(dataset.get("slug") or dataset.get("id")),
                name=str(dataset.get("title") or dataset.get("slug")),
                area=", ".join(areas[:3]),
                gtfs_url=str(gtfs[0]["url"]),
                realtime_urls=tuple(dict.fromkeys(str(r["url"]) for r in trip_updates)),
                alerts_urls=tuple(dict.fromkeys(str(r["url"]) for r in alerts)),
                bikes_urls=tuple(dict.fromkeys(url for area in _areas(dataset) for url in bikes.get(area, ()))),
            )
        )
    return sorted(networks, key=lambda n: fold(n.name))


def _areas(dataset: dict[str, Any]) -> list[tuple[str, str]]:
    """The areas a dataset covers (commune, group of communes, region…), by their official code."""
    return [
        (str(a["type"]), str(a["insee"]))
        for a in dataset.get("covered_area") or []
        if isinstance(a, dict) and a.get("type") and a.get("insee")
    ]


def _bike_feeds(datasets: Iterable[Any]) -> dict[tuple[str, str], list[str]]:
    """GBFS feeds of the bike-share systems with stations, by area. Free-floating bikes and scooters have none, and the
    kind of vehicle is not always filled in: the name of the dataset tells then."""
    feeds: dict[tuple[str, str], list[str]] = {area: [url] for area, url in BIKES_OUTSIDE_CATALOG.items()}
    for dataset in datasets:
        if not isinstance(dataset, dict) or dataset.get("type") != "vehicles-sharing":
            continue
        kinds = dataset.get("sub_types") or []
        if "bicycle" not in kinds if kinds else not BIKE_SLUG.search(str(dataset.get("slug") or "")):
            continue
        if "freefloating" in kinds:
            continue
        urls = [
            str(r.get("original_url") or r.get("url") or "")
            for r in dataset.get("resources") or []
            if isinstance(r, dict) and str(r.get("format", "")).lower() == "gbfs" and r.get("is_available", True)
        ]
        # A dataset may list each feed of the system, or the same system twice: its index alone, once.
        index = next((u for u in urls if u.startswith("http") and not GBFS_PART.search(u)), None)
        if index:
            for area in _areas(dataset):
                feeds.setdefault(area, []).append(index)
    return feeds


def _has(resource: dict[str, Any], feature: str) -> bool:
    return feature in [str(f).lower() for f in resource.get("features") or []]


def search_networks(networks: Iterable[GtfsNetwork], query: str) -> list[GtfsNetwork]:
    """Networks whose name, area or id contain every word of the query (case and accents ignored)."""
    words = fold(query).split()
    return [n for n in networks if all(w in fold(f"{n.name} {n.area} {n.id}") for w in words)]


async def fetch_catalog(session: aiohttp.ClientSession) -> list[GtfsNetwork]:
    """Every network of transport.data.gouv.fr with a GTFS-RT feed."""
    try:
        async with session.get(CATALOG_URL, timeout=TIMEOUT) as resp:
            if resp.status >= 400:
                raise ProviderError(f"transport.data.gouv.fr answered HTTP {resp.status}")
            data = await resp.json(content_type=None)
    except TimeoutError as err:
        raise ProviderError("Timeout while calling transport.data.gouv.fr") from err
    except (aiohttp.ClientError, ValueError) as err:
        raise ProviderError(f"Cannot read the transport.data.gouv.fr catalogue: {err}") from err
    if not isinstance(data, list):
        raise ProviderError("Unexpected response from transport.data.gouv.fr")
    return catalog_networks(data)


class GtfsProvider(Provider):
    """A GTFS + GTFS-RT network of the national catalogue."""

    id = "gtfs"
    name = "GTFS-RT"
    area = "transport.data.gouv.fr"
    url = "https://transport.data.gouv.fr"
    needs_network = True
    has_mobility = True

    def __init__(self, session: aiohttp.ClientSession, api_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(session, api_key, **kwargs)
        if not self.network:
            raise ProviderError("No GTFS network chosen")
        self.feed = GtfsNetwork.from_dict(self.network)
        self.network_name = self.feed.name
        self._static: GtfsStatic | None = None
        self._followed: frozenset[str] = frozenset()
        self._bikes: list[GbfsSystem] | None = None

    @property
    def key(self) -> str:
        return f"{self.id}:{self.feed.id}"

    # ── Static timetable ────────────────────────────────────────────────────────────────────────────────────────
    def _paths(self) -> tuple[Path, Path]:
        base = self.cache_dir or Path(".")
        slug = re.sub(r"[^A-Za-z0-9_-]", "_", self.feed.id)
        return base / f"{slug}.zip", base / f"{slug}.json"

    def follow(self, stops: list[Stop]) -> None:
        self._followed = frozenset(s.id for s in stops)

    async def _load_static(self, *, refresh: bool = False) -> GtfsStatic:
        """The parsed timetable: downloaded when missing or a day old, parsed again when the file changed.

        Parsing a national network takes a minute, so the result is kept on disk next to the zip and read back at
        the next start while the zip stays the same.
        """
        path, _ = self._paths()
        async with _LOCKS.setdefault(path, asyncio.Lock()):
            return await self._load_static_locked(refresh=refresh)

    async def _load_static_locked(self, *, refresh: bool) -> GtfsStatic:
        path, meta_path = self._paths()
        meta = await self._executor(_read_json, meta_path)
        fetched = float(meta.get("fetched") or 0)
        stale = refresh and time.time() - fetched >= STATIC_REFRESH.total_seconds()
        exists = await self._executor(path.exists)
        if not exists or stale or meta.get("url") != self.feed.gtfs_url:
            try:
                await self._download(path, meta_path, meta if exists and meta.get("url") == self.feed.gtfs_url else {})
            except ProviderError:
                if not exists:
                    raise
                _LOGGER.warning("Could not refresh the %s timetable, keeping the one on disk", self.network_name)
        version = await self._executor(_file_version, path)
        cached = _STATIC.get(path)
        if cached is None or cached[0] != version:
            static = await self._executor(_read_cache, _cache_path(path), version)
            if static is None:
                wanted = self._followed | (cached[1].timetable.stop_ids if cached and cached[1].timetable else set())
                started = time.monotonic()
                static = await self._executor(GtfsStatic.load, path, frozenset(wanted))
                _LOGGER.debug("%s timetable read in %.1f s", self.network_name, time.monotonic() - started)
                await self._executor(_write_cache, _cache_path(path), version, static)
            _STATIC[path] = (version, static)
            cached = _STATIC[path]
        self._static = cached[1]
        return self._static

    async def _download(self, path: Path, meta_path: Path, meta: dict[str, Any]) -> None:
        headers = {}
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]
        partial = path.with_suffix(".part")
        try:
            async with self._session.get(self.feed.gtfs_url, headers=headers, timeout=DOWNLOAD_TIMEOUT) as resp:
                if resp.status == 304:
                    await self._executor(_write_json, meta_path, {**meta, "fetched": time.time()})
                    return
                if resp.status == 429:
                    raise ProviderRateLimitError(f"{self.network_name} timetable quota reached")
                if resp.status >= 400:
                    raise ProviderError(f"{self.network_name} timetable answered HTTP {resp.status}")
                await self._executor(partial.parent.mkdir, 0o755, True, True)
                handle = await self._executor(partial.open, "wb")
                try:
                    size = 0
                    async for chunk in resp.content.iter_chunked(1 << 16):
                        size += len(chunk)
                        if size > MAX_ZIP_BYTES:
                            raise ProviderError(f"The {self.network_name} timetable is too large")
                        await self._executor(handle.write, chunk)
                finally:
                    await self._executor(handle.close)
                etag, modified = resp.headers.get("ETag"), resp.headers.get("Last-Modified")
        except ProviderError:
            await self._executor(partial.unlink, True)
            raise
        except TimeoutError as err:
            raise ProviderError(f"Timeout while downloading the {self.network_name} timetable") from err
        except aiohttp.ClientError as err:
            raise ProviderError(f"Cannot download the {self.network_name} timetable: {err}") from err
        if not await self._executor(_is_timetable, partial):
            await self._executor(partial.unlink, True)
            raise ProviderError(f"The {self.network_name} timetable is not a GTFS zip")
        await self._executor(partial.replace, path)
        await self._executor(
            _write_json,
            meta_path,
            {"url": self.feed.gtfs_url, "etag": etag, "last_modified": modified, "fetched": time.time()},
        )

    async def _timetable(self, static: GtfsStatic, stop_ids: frozenset[str]) -> Timetable:
        if static.timetable is not None and stop_ids <= static.timetable.stop_ids:
            return static.timetable
        async with _LOCKS.setdefault(static.path, asyncio.Lock()):
            if static.timetable is None or not stop_ids <= static.timetable.stop_ids:
                # Read for the union, so that the config flow and the coordinator do not read each other's out.
                wanted = stop_ids | (static.timetable.stop_ids if static.timetable else frozenset())
                static.timetable = await self._executor(static.read_timetable, wanted)
                cached = _STATIC.get(static.path)
                if cached is not None and cached[1] is static:
                    await self._executor(_write_cache, _cache_path(static.path), cached[0], static)
        return static.timetable

    # ── Real time ───────────────────────────────────────────────────────────────────────────────────────────────
    async def _feed(self, url: str) -> Feed:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            async with self._session.get(url, headers=headers, timeout=TIMEOUT) as resp:
                if resp.status == 429:
                    raise ProviderRateLimitError(f"{self.network_name} real-time quota reached")
                if resp.status >= 400:
                    raise ProviderError(f"{self.network_name} real time answered HTTP {resp.status}")
                body = await resp.read()
        except TimeoutError as err:
            raise ProviderError(f"Timeout while calling the {self.network_name} real time") from err
        except aiohttp.ClientError as err:
            raise ProviderError(f"Cannot reach the {self.network_name} real time: {err}") from err
        try:
            return parse_feed(body)
        except DecodeError as err:
            raise ProviderError(f"Invalid GTFS-RT feed from {self.network_name}: {err}") from err

    async def _trip_updates(self) -> dict[str, TripUpdate]:
        updates: dict[str, TripUpdate] = {}
        errors: list[ProviderError] = []
        for url in self.feed.realtime_urls:
            try:
                feed = await self._feed(url)
            except ProviderError as err:
                errors.append(err)
                continue
            for update in feed.trip_updates:
                if update.trip_id:
                    updates[update.trip_id] = update
        if errors and len(errors) == len(self.feed.realtime_urls):
            raise errors[0]
        return updates

    # ── Provider API ────────────────────────────────────────────────────────────────────────────────────────────
    async def prepare(self) -> None:
        await self._load_static()

    async def search_stops(self, query: str) -> list[Stop]:
        static = await self._load_static()
        words = fold(query).split()
        if not words:
            return []
        found = [
            Stop(id=stop_id, name=tidy_name(name), mode=static.mode_of(stop_id), latitude=lat, longitude=lon)
            for stop_id, (name, lat, lon, _) in static.stops.items()
            if all(w in fold(name) for w in words) and stop_id in static.stop_routes
        ]
        return sorted(found, key=lambda s: (MODE_ORDER.index(s.mode), s.name.lower(), s.id))[:60]

    async def served_lines(self, stops: list[Stop]) -> dict[str, list[str]]:
        static = self._static or await self._load_static()
        names = {route_id: line.short_name for route_id, line in static.lines.items()}
        return {
            stop.key: sorted({names[r] for r in static.stop_routes.get(stop.id, ()) if r in names}) for stop in stops
        }

    async def destinations(self, stops: list[Stop]) -> dict[str, list[str]]:
        static = self._static or await self._load_static()
        return {stop.key: sorted({tidy_name(h) for h in static.stop_headsigns.get(stop.id, ())}) for stop in stops}

    async def lines_at_stop(self, stop: Stop, lines: dict[str, Line] | None = None) -> list[Line]:
        static = self._static or await self._load_static()
        found = [static.lines[r] for r in static.stop_routes.get(stop.id, ()) if r in static.lines]
        return sorted(found, key=lambda line: (MODE_ORDER.index(line.mode or "bus"), _natural(line.short_name)))

    async def lines(self) -> dict[str, Line]:
        # Called once a day by the coordinator: the moment to fetch a newer timetable.
        static = await self._load_static(refresh=True)
        return dict(static.lines)

    async def departures(self, stops: list[Stop]) -> dict[str, list[Departure]]:
        self._followed |= frozenset(s.id for s in stops)
        static = self._static or await self._load_static()
        result: dict[str, list[Departure]] = {stop.key: [] for stop in stops}
        timetable = await self._timetable(static, frozenset(s.id for s in stops))
        try:
            updates = await self._trip_updates()
        except ProviderError as err:
            # The timetable alone is still worth showing; the coordinator notes the failure only when nothing is left.
            _LOGGER.debug("%s real time unavailable, timetable only: %s", self.network_name, err)
            updates = {}
        zone = dt_util.get_time_zone(static.timezone) or dt_util.get_default_time_zone()
        now = dt_util.now(zone)

        def scheduled_at(stop: Stop, horizon: timedelta) -> list[Departure]:
            items = _scheduled(static, timetable.passages.get(stop.id, []), zone, now, horizon)
            found = [d for d in (_apply(static, stop.id, item, updates) for item in items) if d is not None]
            found.extend(_added(static, stop.id, updates, now))
            found.sort(key=lambda d: d.departure)
            return found

        for stop in stops:
            within = [d for d in scheduled_at(stop, HORIZON) if now - PAST <= d.departure <= now + HORIZON]
            if within:
                result[stop.key] = within[:PER_STOP]
            else:
                # Nothing in the next HORIZON: keep the card alive with the next departures (e.g. tomorrow morning).
                result[stop.key] = [d for d in scheduled_at(stop, LOOKAHEAD) if d.departure >= now - PAST][:PER_STOP]
        return result

    async def _bike_systems(self) -> list[GbfsSystem]:
        if self._bikes is None:
            urls = self.feed.bikes_urls
            if urls is None:
                # An entry added before the bikes: the catalogue tells, asked once.
                catalog = await fetch_catalog(self._session)
                urls = next((n.bikes_urls for n in catalog if n.id == self.feed.id), None) or ()
            self._bikes = [GbfsSystem(url, self._get_json) for url in urls]
        return self._bikes

    async def mobility(self) -> list[Mobility]:
        """The bike-share stations of the network's area (no national feed tells the park-and-rides' free spaces)."""
        found: dict[str, Mobility] = {}
        for station in await self._mobility_from(*(system.stations for system in await self._bike_systems())):
            # Two systems of one area may number their stations alike.
            unique = station if station.key not in found else replace(station, id=f"{station.id}-2")
            found[unique.key] = unique
        return list(found.values())

    async def stop_location(self, stop: Stop) -> tuple[float, float] | None:
        static = self._static or await self._load_static()
        _, lat, lon, _ = static.stops.get(stop.id, ("", None, None, None))
        return (float(lat), float(lon)) if lat is not None and lon is not None else None

    async def alerts(self) -> list[Alert]:
        if not self.feed.alerts_urls:
            return []
        static = self._static or await self._load_static()
        now = int(dt_util.utcnow().timestamp())
        alerts: dict[str, Alert] = {}
        for url in self.feed.alerts_urls:
            feed = await self._feed(url)
            for item in feed.alerts:
                if item.periods and not any((s or 0) <= now <= (e or now) for s, e in item.periods):
                    continue
                routes = set(item.route_ids)
                for stop_id in item.stop_ids:
                    routes |= static.stop_routes.get(stop_id, set())
                start = min((s for s, _ in item.periods if s), default=None)
                end = max((e for _, e in item.periods if e), default=None)
                alerts[item.id or item.header] = Alert(
                    id=item.id or item.header,
                    title=item.header or item.description[:80],
                    description=item.description,
                    level=item.level,
                    line_ids=tuple(sorted(routes)),
                    start=dt_util.utc_from_timestamp(start) if start else None,
                    end=dt_util.utc_from_timestamp(end) if end else None,
                    url=item.url,
                )
        return by_level(alerts.values())


def _scheduled(
    static: GtfsStatic,
    passages: list[tuple[int, str, int]],
    zone: tzinfo,
    now: datetime,
    horizon: timedelta = HORIZON,
) -> list[tuple[datetime, str, int, str]]:
    """Passages of the services around now in the coming hours: (time, trip, sequence, service date)."""
    found = []
    for day in (now.date() - timedelta(days=1), now.date(), now.date() + timedelta(days=1)):
        # GTFS times count from noon minus 12 h, which is midnight except on daylight saving days.
        base = datetime(day.year, day.month, day.day, 12, tzinfo=zone) - timedelta(hours=12)
        low, high = (now - PAST - base).total_seconds() - 3600, (now + horizon - base).total_seconds()
        for seconds, trip_id, sequence in passages:
            if seconds < low or seconds > high:
                continue
            trip = static.trips.get(trip_id)
            if trip is not None and static.runs(trip[1], day):
                found.append((base + timedelta(seconds=seconds), trip_id, sequence, day.strftime("%Y%m%d")))
    return found


def _apply(
    static: GtfsStatic, stop_id: str, item: tuple[datetime, str, int, str], updates: dict[str, TripUpdate]
) -> Departure | None:
    """A scheduled passage with its real-time correction; None when the trip is cancelled or skips the stop."""
    scheduled, trip_id, sequence, service_date = item
    route_id, _, headsign, direction, number = static.trips[trip_id]
    line = static.lines.get(route_id)
    update = updates.get(trip_id)
    if update is not None and update.start_date and update.start_date != service_date:
        update = None
    when, realtime = scheduled, False
    if update is not None:
        if update.relationship == TRIP_CANCELED:
            return None
        matched, previous = None, None
        for stu in update.stop_time_updates:
            if (stu.stop_sequence is not None and stu.stop_sequence == sequence) or (
                stu.stop_sequence is None and stu.stop_id == stop_id
            ):
                matched = stu
                break
            if stu.stop_sequence is not None and stu.stop_sequence < sequence:
                previous = stu
        if matched is not None and matched.relationship == STOP_SKIPPED:
            return None
        source = matched or previous
        if source is not None and source.relationship != STOP_NO_DATA:
            if matched is not None and (matched.departure_time or matched.arrival_time):
                when = dt_util.utc_from_timestamp(matched.departure_time or matched.arrival_time or 0)
                realtime = True
            else:
                delay = source.departure_delay if source.departure_delay is not None else source.arrival_delay
                if delay is not None:
                    when, realtime = scheduled + timedelta(seconds=delay), True
        elif update.delay is not None:
            when, realtime = scheduled + timedelta(seconds=update.delay), True
    return Departure(
        line_id=route_id,
        line=line.short_name if line else route_id,
        destination=tidy_name(headsign),
        departure=when,
        realtime=realtime,
        scheduled=scheduled if realtime else None,
        direction=direction,
        trip_id=trip_id,
        train_number=number,
    )


def _added(static: GtfsStatic, stop_id: str, updates: dict[str, TripUpdate], now: datetime) -> list[Departure]:
    """Trips of the real-time feed that the timetable does not have (extra runs), with a time at the stop."""
    found = []
    for update in updates.values():
        if update.trip_id in static.trips or not update.route_id or update.relationship == TRIP_CANCELED:
            continue
        for stu in update.stop_time_updates:
            moment = stu.departure_time or stu.arrival_time
            if stu.stop_id == stop_id and moment and stu.relationship != STOP_SKIPPED:
                line = static.lines.get(update.route_id)
                found.append(
                    Departure(
                        line_id=update.route_id,
                        line=line.short_name if line else update.route_id,
                        destination=tidy_name(_terminus(static, update, stop_id)),
                        departure=dt_util.utc_from_timestamp(moment),
                        realtime=True,
                        direction=update.direction_id,
                        trip_id=update.trip_id,
                    )
                )
    return [d for d in found if d.departure >= now - PAST]


def _unhelpful(headsign: str) -> bool:
    """A headsign that names no place: empty, or a bare train number (e.g. SNCF TGV "8719")."""
    return not headsign or headsign.strip().isdigit()


def _terminus(static: GtfsStatic, update: TripUpdate, boarding: str) -> str:
    """The last served stop's name from a real-time trip update, or '' when it is not known.

    Returns '' when the only known stop is where the traveller boards, since that is an
    origin, not a destination.
    """
    stops = [stu for stu in update.stop_time_updates if stu.stop_id]
    if not stops:
        return ""
    sequenced = [stu for stu in stops if stu.stop_sequence is not None]
    last = max(sequenced, key=lambda stu: stu.stop_sequence) if sequenced else stops[-1]
    if last.stop_id == boarding:
        return ""
    name = static.stops.get(last.stop_id or "")
    return name[0] if name else ""


def _natural(name: str) -> tuple[int, str]:
    digits = re.match(r"\d+", name)
    return (int(digits.group()) if digits else 10_000, name)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _file_version(path: Path) -> tuple[float, int]:
    """What tells a GTFS zip from the next one: its modification time and size."""
    stat = path.stat()
    return (stat.st_mtime, stat.st_size)


def _cache_path(zip_path: Path) -> Path:
    """Where the parsed GTFS of a zip is kept: next to it, `<slug>.cache.json`."""
    return zip_path.with_name(zip_path.stem + CACHE_SUFFIX)


def _static_to_json(static: GtfsStatic) -> dict[str, Any]:
    """GtfsStatic as plain JSON data: tuples as lists, sets sorted, dates in ISO format."""
    tt = static.timetable
    return {
        "timezone": static.timezone,
        "stops": static.stops,
        "lines": {k: asdict(v) for k, v in static.lines.items()},
        "trips": static.trips,
        "calendar": {
            k: [sorted(days), start.isoformat(), end.isoformat()] for k, (days, start, end) in static.calendar.items()
        },
        "exceptions": {k: {d.isoformat(): on for d, on in v.items()} for k, v in static.exceptions.items()},
        "stop_routes": {k: sorted(v) for k, v in static.stop_routes.items()},
        "stop_headsigns": {k: sorted(v) for k, v in static.stop_headsigns.items()},
        "timetable": None if tt is None else {"stop_ids": sorted(tt.stop_ids), "passages": tt.passages},
    }


def _static_from_json(data: dict[str, Any], zip_path: Path) -> GtfsStatic:
    """The reverse of _static_to_json (raises KeyError, TypeError or ValueError on a malformed file)."""
    tt = data["timetable"]
    return GtfsStatic(
        path=zip_path,
        timezone=str(data["timezone"]),
        stops={k: tuple(v) for k, v in data["stops"].items()},
        lines={k: Line(**v) for k, v in data["lines"].items()},
        trips={k: tuple(v) for k, v in data["trips"].items()},
        calendar={
            k: (set(v[0]), date.fromisoformat(v[1]), date.fromisoformat(v[2])) for k, v in data["calendar"].items()
        },
        exceptions={k: {date.fromisoformat(d): bool(on) for d, on in v.items()} for k, v in data["exceptions"].items()},
        stop_routes={k: set(v) for k, v in data["stop_routes"].items()},
        stop_headsigns={k: set(v) for k, v in data["stop_headsigns"].items()},
        timetable=None
        if tt is None
        else Timetable(
            stop_ids=frozenset(tt["stop_ids"]),
            passages={k: [tuple(p) for p in v] for k, v in tt["passages"].items()},
        ),
    )


def _read_cache(path: Path, version: tuple[float, int]) -> GtfsStatic | None:
    """The GTFS parsed at a previous start, when it was parsed from this very zip (else None: read the zip)."""
    # The pickle of the versions before 1.7.6 is never read (a file read back must not be able to run code): dropped.
    path.with_name(path.name.removesuffix(CACHE_SUFFIX) + ".cache").unlink(missing_ok=True)
    try:
        data = json_loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, *JSON_DECODE_EXCEPTIONS) as err:
        _LOGGER.debug("Ignoring the GTFS cache %s: %s", path.name, err)
        return None
    if (
        not isinstance(data, dict)
        or data.get("format") != CACHE_VERSION
        or tuple(data.get("zip") or ()) != tuple(version)
    ):
        return None
    try:
        return _static_from_json(data["static"], path.with_name(path.name.removesuffix(CACHE_SUFFIX) + ".zip"))
    except (KeyError, TypeError, ValueError, IndexError, AttributeError) as err:  # damaged: read again from the zip
        _LOGGER.debug("Ignoring the GTFS cache %s: %s", path.name, err)
        return None


def _write_cache(path: Path, version: tuple[float, int], static: GtfsStatic) -> None:
    """Keep the parsed GTFS for the next start (written aside, then moved, so a crash never leaves half a file)."""
    partial = path.with_name(path.name + ".part")
    try:
        partial.write_bytes(
            json_bytes({"format": CACHE_VERSION, "zip": list(version), "static": _static_to_json(static)})
        )
        partial.replace(path)
    except (OSError, TypeError) as err:
        _LOGGER.warning("Could not keep the parsed timetable %s: %s", path.name, err)
        partial.unlink(missing_ok=True)
