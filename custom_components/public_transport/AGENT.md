# Public Transport Integration — Agent Context

## Purpose
Home Assistant custom integration for the next departures at public transport stops, network by network
(providers). Networks: STAR (Rennes, data.explore.star.fr, Opendatasoft Explore API v2.1), IDFM (PRIM SIRI Lite + IDFM open data),
TCL (data.grandlyon.com rdata), CTS (api.cts-strasbourg.eu SIRI 2.0) and a generic GTFS + GTFS-RT provider for every
network of transport.data.gouv.fr with real time.
Ships its own Lovelace cards (`frontend/public-transport-card.js`), served by the integration itself.

## Architecture

```
custom_components/public_transport/
├── __init__.py        # Setup, card registration (Lovelace resources), refresh action, one coordinator per network in hass.data
├── coordinator.py     # NetworkCoordinator: departures of every stop of a network in one request; lines daily, alerts every 5 min; keeps the last data on failure (last_error)
├── providers/base.py  # Provider ABC, Stop / Line / Departure / Alert dataclasses, errors
├── providers/star.py  # STAR provider (passages, stops, dessertes, lines, alerts datasets)
├── providers/gtfs.py  # Generic GTFS + GTFS-RT provider: catalogue of transport.data.gouv.fr, GTFS zip cached in .storage, timetable + trip updates
├── providers/gtfs_rt.py # Hand-written protobuf reader for GTFS-RT (trip updates, alerts): no dependency
├── providers/siri.py  # SIRI / SIRI Lite JSON helpers (stop monitoring, general messages) + SiriMonitoringProvider
├── providers/idfm.py, cts.py, tcl.py  # Île-de-France Mobilités (key), CTS Strasbourg (token), TCL Lyon (login:password)
├── config_flow.py     # Network (+ API key) → [GTFS: catalogue search → network → download progress] → search → stop → lines; options
├── entity.py          # Base entity: one service device per stop (config entry)
├── sensor.py          # Next departure per stop (card's source) and per followed line (timestamps)
├── binary_sensor.py   # Traffic alert per stop
├── diagnostics.py     # API key redacted
└── frontend/public-transport-card.js   # Vanilla JS cards (public-transport-card, public-transport-mini-card) + editor
```

## Notes
- One config entry per stop; unique id `<provider key>_<mode>:<stop_id>` (provider key = provider id, or `gtfs:<dataset>`).
  Entry data keeps `line_names` for sensor names, and `network` (dataset id, name, GTFS and GTFS-RT URLs) for GTFS.
- Coordinators in hass.data[DOMAIN] are keyed by the provider key (`network_key(entry.data)`): one per GTFS network.
- GTFS: the parsed zip is shared by every provider instance (`_STATIC`, keyed by file path and (mtime, size)), read
  under one lock per file (`_LOCKS`) and kept as plain JSON next to the zip (`<slug>.cache.json`, `_static_to_json` / `_static_from_json`; never a pickle, the old `<slug>.cache` is deleted unread; `CACHE_VERSION`: bump it when
  GtfsStatic changes shape) so a restart skips the parsing. The timetable of the followed stops (`Provider.follow`,
  told by the coordinator) is read in the same pass over stop_times; a stop added later triggers a second pass (union).
- Setup never waits for the network: entities are added, then `NetworkCoordinator.async_fetch_new_stops` fetches in the
  background — once the last stop of the network starting with it has joined (`_starting_stops`), else at HA start.
  Entities are unavailable while the coordinator has no data; updates are serialized by the coordinator's lock.
- Field names of IDFM, TCL and CTS come from their documentation and community clients (Nov. 2026), not from captured
  answers: check them first if a network shows nothing.
- Bike stations and park-and-rides (`Mobility`, kind `bike` / `park`, key `<kind>:<id>`): providers with `has_mobility` implement `mobility()` (STAR: `vls-stations-etat-tr`, `tco-parcsrelais-star-etat-tr`, fields captured Nov. 2026) and `stop_location()`. Elsewhere the bikes come from GBFS (`providers/gbfs.py`, versions 1 to 3): a fixed feed for IDFM, TCL and CTS, and for a GTFS network the systems of the same `covered_area` in the catalogue (`GtfsNetwork.bikes_urls`, looked up once for the entries added before). `_mobility_from` keeps the sources that answer. TCL car parks (`tclparcrelaistr`) have no coordinates and need the account: written from a published answer, not checked live. Entry options `mobility` (keys followed) and `mobility_names` (names at choice time); the options step offers them nearest first within `MOBILITY_RADIUS` (all by name when the stop's place is unknown) plus the followed ones. The coordinator fetches them at every update only while an entry follows one (`_mobility_wanted`), keeping the last ones on failure; `MobilitySensor` per followed key, `nearby` attribute on the stop sensor; card strip `show_nearby` (`_renderNearby`, detail toggled by `_nearby`).
- Logos: frontend/logos/<provider key with ":" as "-">.svg, exposed as the stop sensor's `logo` attribute.
- The coordinator has no config entry (shared): setup asks for its first fetch when the stop is new, unload removes the stop and drops the coordinator when empty.
- STAR `precision`: "Temps réel" = real time, "Applicable" = timetable; a string in the bus dataset, a list in the metro one.
  Only bus passages have `departtheorique` (delay = depart − departtheorique). Alert `niveau`: list of labels
  (Mineure 1, Bloquante 2, Majeure 3) or a number 1-3. Field names checked against portal answers captured in Oct. 2026 and the dataset schemas.
- Stop step labels: bus lines (dessertes) + destinations of the coming passages (`destinations()`), to tell platforms apart.
- Card: countdown re-rendered every 15 s; approaching ≤ 2 min (scene `arriving`, pulsing countdown); approach bar from 10 min (`TRANSPORT_APPROACH`). Full card: banner (sky, CSS street/track band under the whole width, scene SVG at the right in a 200 × 128 box, night with the HA dark mode alone), the next departure of the selected tab, tabs (All + one per stop) when several stops, then the following departures grouped by line + destination (`_groups`). Mini card: the banner tells the next departure of all stops, then its approach bar. Translations split at release (scripts/split-frontend.mjs).
