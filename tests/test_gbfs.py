"""Bike-share stations of the other networks (GBFS) and their park-and-rides: IDFM, TCL, CTS and the GTFS networks."""

from __future__ import annotations

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component

from custom_components.public_transport.config_flow import _station_choices, _stations_selector
from custom_components.public_transport.const import DOMAIN
from custom_components.public_transport.providers import (
    Mobility,
    ProviderAuthError,
    ProviderError,
    Stop,
    create_provider,
    cts,
    gbfs,
    idfm,
    tcl,
)
from custom_components.public_transport.providers.gtfs import CATALOG_URL, GtfsNetwork, catalog_networks

BIKES = "https://bikes.example/gbfs.json"


def mock_system(aioclient_mock, url: str, stations: list[dict], status: list[dict], *, version: int = 2) -> str:
    """A GBFS system at `url`; returns the URL of its status feed."""
    base = f"https://feeds.example/{abs(hash(url))}"
    feeds = [
        {"name": "station_information", "url": f"{base}/info"},
        {"name": "station_status", "url": f"{base}/status"},
    ]
    aioclient_mock.get(url, json={"data": {"feeds": feeds} if version == 3 else {"en": {"feeds": feeds}}})
    aioclient_mock.get(f"{base}/info", json={"data": {"stations": stations}})
    aioclient_mock.get(f"{base}/status", json={"data": {"stations": status}})
    return f"{base}/status"


def provider(hass: HomeAssistant, name: str, key: str | None = "key", **kwargs):
    return create_provider(name, async_get_clientsession(hass), key, **kwargs)


async def test_version_1_with_numbers_for_ids_and_flags(hass: HomeAssistant, aioclient_mock) -> None:
    """Vélib'."""
    mock_system(
        aioclient_mock,
        idfm.VELIB,
        [{"station_id": 213688169, "name": "Benjamin Godard - Victor Hugo", "lat": 48.86, "lon": 2.27, "capacity": 35}],
        [
            {
                "station_id": 213688169,
                "num_bikes_available": 20,
                "num_docks_available": 15,
                "is_installed": 1,
                "is_renting": 0,
            }
        ],
    )
    assert await provider(hass, "idfm").mobility() == [
        Mobility("213688169", "bike", "Benjamin Godard - Victor Hugo", 20, 35, 15, False, 48.86, 2.27)
    ]


async def test_version_3_names_and_vehicles(hass: HomeAssistant, aioclient_mock) -> None:
    status = mock_system(
        aioclient_mock,
        BIKES,
        [
            {
                "station_id": "1",
                "name": [{"text": "Town hall", "language": "en"}, {"text": "Mairie", "language": "fr"}],
            },
            {"station_id": "2", "name": [{"text": "001-PRÉFECTURE", "language": "de"}]},
        ],
        [{"station_id": "1", "num_vehicles_available": 4, "num_docks_available": 37, "is_renting": True}],
        version=3,
    )
    system = gbfs.GbfsSystem(BIKES, provider(hass, "idfm")._get_json)
    first, second = await system.stations()
    assert (first.name, first.available, first.docks, first.open) == ("Mairie", 4, 37, True)
    # A station that the status leaves out: no figure, rather than none left.
    assert (second.name, second.available, second.docks) == ("PRÉFECTURE", None, None)
    # The next update only asks for the figures.
    aioclient_mock.mock_calls.clear()
    await system.stations()
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [status]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("1024 - ROUVILLE", "ROUVILLE"),
        ("02 - Parvis de la gare", "Parvis de la gare"),
        ("8-Mai-1945", "8-Mai-1945"),
        ("11 Novembre", "11 Novembre"),
        (None, ""),
    ],
)
def test_station_names(name, expected) -> None:
    assert gbfs._name(name) == expected


@pytest.mark.parametrize(
    "answer", [{"json": []}, {"json": {"data": {"en": {"feeds": []}}}}, {"status": 403}, {"status": 500}]
)
async def test_unusable_feed(hass: HomeAssistant, aioclient_mock, answer) -> None:
    aioclient_mock.get(idfm.VELIB, **answer)
    with pytest.raises(ProviderError) as err:
        await provider(hass, "idfm").mobility()
    # The key of the network is not to blame.
    assert not isinstance(err.value, ProviderAuthError)


PARKS_TCL = f"{tcl.API}/{tcl.PARK_RIDES}/all.json"
VEN = {"id": "VEN", "nom": "Parc Relais TCL Gare de Vénissieux", "capacite": 745, "nb_tot_place_dispo": 0}


async def test_tcl(hass: HomeAssistant, aioclient_mock) -> None:
    mock_system(aioclient_mock, tcl.VELOV, [{"station_id": "1024", "name": "1024 - ROUVILLE"}], [])
    aioclient_mock.get(
        PARKS_TCL,
        json={
            "values": [
                VEN,
                {**VEN, "id": "FEY", "nom": "Parc Relais TCL Feyssine", "nb_tot_place_dispo": -1},
                {**VEN, "id": "GREY", "nb_tot_place_dispo": None},
            ]
        },
    )
    bike, full, unknown = await provider(hass, "tcl", "login:password").mobility()
    assert (bike.key, bike.name) == ("bike:1024", "ROUVILLE")
    assert (full.key, full.name, full.available, full.capacity) == ("park:VEN", "Gare de Vénissieux", 0, 745)
    assert (unknown.key, unknown.available) == ("park:FEY", None)


async def test_a_source_failing_keeps_the_other(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(tcl.VELOV, status=503)
    aioclient_mock.get(PARKS_TCL, json={"values": [VEN]})
    network = provider(hass, "tcl", "login:password")
    assert [m.key for m in await network.mobility()] == ["park:VEN"]
    aioclient_mock.clear_requests()
    aioclient_mock.get(tcl.VELOV, status=503)
    aioclient_mock.get(PARKS_TCL, status=404)
    with pytest.raises(ProviderError):
        await network.mobility()
    aioclient_mock.clear_requests()
    aioclient_mock.get(tcl.VELOV, status=503)
    aioclient_mock.get(PARKS_TCL, status=401)
    with pytest.raises(ProviderAuthError):
        await network.mobility()


async def test_cts(hass: HomeAssistant, aioclient_mock) -> None:
    mock_system(aioclient_mock, cts.VELHOP, [{"station_id": "245557155", "name": "Bischheim Gare"}], [])
    park = {
        "nom_parking": "Parking Baggersee",
        "idsurfs": "1376_DEP_2",
        "etat": 1,
        "total": 460,
        "libre": 411,
        "position": {"lon": 7.73, "lat": 48.54},
        "parking_relais": "oui",
    }
    aioclient_mock.get(
        cts.PARKS,
        json={
            "results": [
                park,
                {**park, "idsurfs": "closed", "etat": 2},
                {**park, "idsurfs": "unknown", "etat": 0, "libre": 0},
                {**park, "idsurfs": "city", "parking_relais": "non"},
            ]
        },
    )
    network = provider(hass, "cts")
    bike, opened, closed, unknown = await network.mobility()
    assert bike.name == "Bischheim Gare"
    assert opened == Mobility("1376_DEP_2", "park", "Baggersee", 411, 460, None, True, 48.54, 7.73)
    assert (closed.key, closed.open) == ("park:closed", False)
    assert (unknown.available, unknown.open) == (None, True)
    # The key of CTS is not sent to the other sites.
    assert all("Authorization" not in (call[3] or {}) for call in aioclient_mock.mock_calls)


async def test_stop_locations(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(
        f"{tcl.API}/{tcl.STOPS}/all.json", json={"values": [{"id": 1, "nom": "Bellecour", "lat": 45.75, "lon": 4.83}]}
    )
    network = provider(hass, "tcl", "login:password")
    assert await network.stop_location(Stop("1", "Bellecour", "bus")) == (45.75, 4.83)
    assert await network.stop_location(Stop("2", "Perrache", "bus")) is None
    aioclient_mock.get(
        f"{idfm.OPENDATA}/arrets-lignes/records", json={"results": [{"stop_lat": "48.85", "stop_lon": "2.34"}]}
    )
    assert await provider(hass, "idfm").stop_location(Stop("IDFM:463158", "Châtelet", "metro")) == (48.85, 2.34)


def area(code: str, kind: str = "epci") -> list[dict]:
    return [{"type": kind, "nom": code, "insee": code}]


def bikes(slug: str, code: str, kinds: list[str], *urls: str) -> dict:
    return {
        "slug": slug,
        "type": "vehicles-sharing",
        "sub_types": kinds,
        "covered_area": area(code),
        "resources": [{"format": "gbfs", "original_url": url, "url": "https://redirect.example"} for url in urls],
    }


def network(slug: str, code: str) -> dict:
    return {
        "slug": slug,
        "title": slug.title(),
        "type": "public-transit",
        "covered_area": area(code),
        "resources": [
            {"format": "GTFS", "url": f"https://{slug}.example/gtfs.zip"},
            {"format": "gtfs-rt", "url": f"https://{slug}.example/rt"},
        ],
    }


CATALOG = [
    network("tisseo", "1"),
    network("naolib", "244400404"),
    network("other", "3"),
    bikes("velotoulouse", "1", ["bicycle"], "https://t.example/v2/station_status.json", "https://t.example/gbfs.json"),
    bikes("vls-sans-type", "1", [], BIKES),
    bikes("yego-gbfs-toulouse", "1", [], "https://scooters.example/gbfs"),
    bikes("lime", "1", ["bicycle", "freefloating"], "https://lime.example/gbfs.json"),
    bikes("citiz", "1", ["carsharing"], "https://cars.example/gbfs.json"),
]


def test_bikes_of_the_same_area() -> None:
    found = {n.id: n for n in catalog_networks(iter(CATALOG))}
    assert found["tisseo"].bikes_urls == ("https://t.example/gbfs.json", BIKES)
    assert found["naolib"].bikes_urls == ("https://api.cyclocity.fr/contracts/nantes/gbfs/v3/gbfs.json",)
    assert found["other"].bikes_urls == ()
    for item in found.values():
        assert GtfsNetwork.from_dict(item.as_dict()) == item


async def test_gtfs_entry_added_before_the_bikes(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(CATALOG_URL, json=CATALOG)
    mock_system(aioclient_mock, "https://t.example/gbfs.json", [{"station_id": "1", "name": "A"}], [])
    mock_system(aioclient_mock, BIKES, [{"station_id": "1", "name": "B"}], [])
    old = {k: v for k, v in catalog_networks(CATALOG)[-1].as_dict().items() if k != "bikes_urls"}
    assert old["id"] == "tisseo"
    transit = provider(hass, "gtfs", None, network=old)
    # Two systems with the same station number: both are kept.
    assert [(m.key, m.name) for m in await transit.mobility()] == [("bike:1", "A"), ("bike:2-1", "B")]
    await transit.mobility()
    assert sum(str(call[1]) == CATALOG_URL for call in aioclient_mock.mock_calls) == 1


async def test_a_system_down_does_not_lend_its_stations(hass: HomeAssistant, aioclient_mock) -> None:
    """The station 1 of the second system never stands for the followed station 1 of the first one."""
    mock_system(aioclient_mock, BIKES, [{"station_id": "1", "name": "B"}], [])
    aioclient_mock.get("https://t.example/gbfs.json", status=503)
    transit = provider(hass, "gtfs", None, network=catalog_networks(CATALOG)[-1].as_dict())
    assert [(m.key, m.name) for m in await transit.mobility()] == [("bike:2-1", "B")]


async def test_known_stations_outlive_a_failed_reading(hass: HomeAssistant, aioclient_mock, monkeypatch) -> None:
    status = mock_system(aioclient_mock, BIKES, [{"station_id": "1", "name": "A"}], [])
    system = gbfs.GbfsSystem(BIKES, provider(hass, "idfm")._get_json)
    await system.stations()
    monkeypatch.setattr(gbfs, "INFORMATION_REFRESH", 0)
    aioclient_mock.clear_requests()
    aioclient_mock.get(BIKES, status=503)
    aioclient_mock.get(status, json={"data": {"stations": [{"station_id": "1", "num_bikes_available": 6}]}})
    assert [(m.name, m.available) for m in await system.stations()] == [("A", 6)]


@pytest.mark.parametrize(
    "answer",
    [[], {"results": None}, {"results": [{"idsurfs": "1", "parking_relais": "oui", "libre": "?", "position": [1]}]}],
)
async def test_cts_odd_answers(hass: HomeAssistant, aioclient_mock, answer) -> None:
    mock_system(aioclient_mock, cts.VELHOP, [], [])
    aioclient_mock.get(cts.PARKS, json=answer)
    assert all(m.available is None for m in await provider(hass, "cts").mobility())


async def test_flow_gtfs_bikes_alone(hass: HomeAssistant, aioclient_mock) -> None:
    """No timetable is downloaded for the bikes alone; the entry keeps its network."""
    aioclient_mock.get(CATALOG_URL, json=[CATALOG[0], CATALOG[4]])
    mock_system(
        aioclient_mock,
        BIKES,
        [{"station_id": "7", "name": "Capitole"}],
        [{"station_id": "7", "num_bikes_available": 3, "num_docks_available": 9}],
    )
    assert await async_setup_component(hass, "http", {})
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"provider": "gtfs"})
    result = await flow.async_configure(result["flow_id"], {"query": "tisseo"})
    result = await flow.async_configure(result["flow_id"], {"network": "tisseo"})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["download", "mobility"]
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "mobility"})
    result = await flow.async_configure(result["flow_id"], {"mobility": ["bike:7"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["network"]["bikes_urls"] == [BIKES]
    assert result["result"].unique_id == "gtfs:tisseo_mobility"
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get("sensor.tisseo_bikes_and_p_r_bikes_at_capitole")
    assert state.state == "3" and state.attributes["docks"] == 9
    assert not any("gtfs.zip" in str(call[1]) for call in aioclient_mock.mock_calls)


async def test_flow_gtfs_departures_from_the_menu(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(CATALOG_URL, json=[CATALOG[0], CATALOG[4]])
    aioclient_mock.get("https://tisseo.example/gtfs.zip", status=503)
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"provider": "gtfs"})
    result = await flow.async_configure(result["flow_id"], {"query": "tisseo"})
    result = await flow.async_configure(result["flow_id"], {"network": "tisseo"})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "download"})
    await hass.async_block_till_done()
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        result = await flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


def test_unplaced_car_parks_are_offered() -> None:
    bike = Mobility("1", "bike", "Near", 1, latitude=45.0, longitude=4.0)
    lost = Mobility("2", "bike", "Lost", 1)
    park = Mobility("VEN", "park", "Vénissieux", 1)
    assert list(_station_choices([park, lost, bike], (45.0, 4.0), [])) == ["bike:1", "park:VEN"]


def test_many_stations_are_a_field_to_type_in() -> None:
    few, many = ({f"bike:{i}": ("A", "A") for i in range(n)} for n in (3, 400))
    assert _stations_selector(few).config["mode"] == "list"
    assert _stations_selector(many).config["mode"] == "dropdown"
