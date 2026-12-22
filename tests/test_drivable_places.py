"""find_nearby returns drivable places in the US, never raw pixels.

Order for a US origin: spots at the normal dark threshold, then Bortle 4 spots, then sights
(signs, plaques, attractions) at the normal threshold, then nothing. Origins the US-only POI index can't serve keep the raw-pixel fallback.
Offline: a flat synthetic sky with one dark patch, and hand-made POI and PAD-US indexes.
"""
import importlib.util
import math
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from unittest.mock import MagicMock

import darkhours.darksky as ds
from darkhours import render_report
from darkhours.format_ctx import FormatCtx

RES = 1 / 240
ORIGIN = (39.0, -90.0)
RADIUS = 20
B3, B4, B9 = 0.78, 1.5, 60.0        # VIIRS radiances inside each Bortle class
RAW_PATCH = (39.0, -89.85)          # Bortle 3, ~8 mi east, no POI on it
B3_SPOT = (39.12, -90.0)            # ~8 mi north
B4_SPOT = (38.88, -90.0)            # ~8 mi south


def _read_window(dataset, min_lat, max_lat, min_lon, max_lon, out_shape=None):
    rows, cols = round((max_lat - min_lat) / RES), round((max_lon - min_lon) / RES)
    row0, col0 = round((75.0 - max_lat) / RES), round((min_lon + 180.0) / RES)
    lat, lon = np.meshgrid(75.0 - (row0 + np.arange(rows) + 0.5) * RES,
                           -180.0 + (col0 + np.arange(cols) + 0.5) * RES, indexing="ij")
    sky = np.full((rows, cols), B9)
    for (a, b), value in ((RAW_PATCH, B3), (B3_SPOT, B3), (B4_SPOT, B4)):
        sky[np.hypot(lat - a, lon - b) < 0.02] = value
    return sky


def _poi_index(*pois, stops=None):
    """pois: (lat, lon, name, type). stops: one (lat, lon, walk, gated, ferry) row per POI."""
    return ds._PoiIndex(
        np.arange(len(pois), dtype=np.uint64),
        np.array([p[0] for p in pois], np.float32), np.array([p[1] for p in pois], np.float32),
        np.arange(len(pois), dtype=np.uint32), [p[2] for p in pois],
        np.array([ds._POI_TYPE_LABELS.index(p[3]) for p in pois], np.uint8),
        None if stops is None else np.array(stops, np.float32))


@pytest.fixture
def search(monkeypatch):
    source = MagicMock()
    source.read_window.side_effect = _read_window
    source.grid_meta.return_value = (-180.0, 75.0, RES, RES)
    backend = MagicMock(raster_source=source)
    backend._name = "local"
    monkeypatch.setattr(ds.ports, "get_backend", lambda: backend)
    monkeypatch.setattr(ds, "_HAS_GLM", False)
    monkeypatch.setattr(ds, "_lake_mask_cache", ds._LAKE_MASK_UNAVAILABLE)
    monkeypatch.setattr(ds, "_get_nominatim_county_city", lambda lat, lon: None)
    monkeypatch.setattr(ds, "_overpass_natural_areas_in_radius", lambda lat, lon, r: [])
    ds._bortle_mem_cache.clear()

    def run(*pois, origin_name="Springfield, IL", origin_bortle=9, restricted=(), stops=None):
        def settlement(lat, lon):
            return origin_name if (lat, lon) == ORIGIN else f"Town {lat:.2f},{lon:.2f}"

        def padus(lat, lon, _index):
            hit = any(math.hypot(lat - a, lon - b) < 0.02 for a, b in restricted)
            return ("Restricted", True) if hit else None

        monkeypatch.setattr(ds, "_settlement", settlement)
        monkeypatch.setattr(ds, "lookup",
                            lambda lat, lon: {"bortle_class": origin_bortle, "sqm": 17.0})
        monkeypatch.setattr(ds, "_load_poi_h3_index", lambda: _poi_index(*pois, stops=stops))
        monkeypatch.setattr(ds, "_load_padus_h3_index", lambda: object())
        monkeypatch.setattr(ds, "_padus_h3_lookup", padus)
        return ds.find_nearby(*ORIGIN, RADIUS)

    yield run
    ds._bortle_mem_cache.clear()


DARK_CAMP = (*B3_SPOT, "Dark Camp", "camp_site")
OVERLOOK = (*B4_SPOT, "Overlook", "viewpoint")
FAR_POI = (45.0, -100.0, "Far Away", "viewpoint")


def _names(result):
    return [c["name"] for c in result["results"]]


@pytest.mark.parametrize("half_height,half_width", [(0.2, 0.25), (0.3001, 0.4007), (1.9, 2.6)])
def test_place_is_read_from_the_pixel_it_is_in(half_height, half_width):
    """Window bounds rarely line up with pixels; that must not shift which one is read."""
    lat0, lon0 = ORIGIN[0] + 0.0013, ORIGIN[1] - 0.0009
    top, left = lat0 + half_height, lon0 - half_width
    rows, cols = round(2 * half_height / RES), round(2 * half_width / RES)
    row0, col0 = round((75.0 - top) / RES), round((left + 180.0) / RES)
    lat_grid, lon_grid = np.meshgrid(75.0 - (row0 + np.arange(rows) + 0.5) * RES,
                                     -180.0 + (col0 + np.arange(cols) + 0.5) * RES, indexing="ij")
    pixel_id = np.add.outer((row0 + np.arange(rows)) * 1e6, col0 + np.arange(cols))
    rng = np.random.default_rng(0)
    pois = [(lat0 + dy * half_height * 0.98, lon0 + dx * half_width * 0.98, f"Place {i}", "viewpoint")
            for i, (dy, dx) in enumerate(rng.uniform(-1, 1, (300, 2)))]
    found = ds._extract_poi_candidates(
        _poi_index(*pois), np.ones((rows, cols), bool), np.full((rows, cols), 3), pixel_id,
        lat0 - half_height, top, left, lon0 + half_width, lat0, lon0,
        lat_grid=lat_grid, lon_grid=lon_grid)
    assert len(found) == 300
    for place in found:
        row, col = math.floor((75.0 - place["lat"]) / RES), math.floor((place["lon"] + 180.0) / RES)
        assert place["sqm"] == row * 1e6 + col


def test_dark_poi_wins_and_bortle_4_is_not_added(search):
    result = search(DARK_CAMP, OVERLOOK)
    assert _names(result) == ["Dark Camp"]
    assert result["has_dark_sky"] is True


@pytest.mark.parametrize("gated,ferry,warnings", [
    (0, 1, ["Car ferry"]), (1, 1, ["Car ferry", "Gated road"]), (0, 0, [])])
def test_a_place_reached_by_car_ferry_says_so(search, gated, ferry, warnings):
    result = search(DARK_CAMP, stops=[(math.nan, math.nan, 0.0, gated, ferry)])
    assert result["results"][0]["warnings"] == warnings


def test_bortle_4_poi_is_offered_instead_of_the_raw_pixel(search):
    result = search(OVERLOOK)
    assert _names(result) == ["Overlook"]
    place = result["results"][0]
    assert (place["bortle_class"], place["is_poi"]) == (4, True)
    assert result["has_dark_sky"] is False
    assert result["best_available"] is None


@pytest.mark.parametrize("poi_type", ["information", "historic", "attraction", "tourism"])
def test_signs_and_sights_are_not_offered_at_bortle_4(search, poi_type):
    assert search((*B4_SPOT, "Marker", poi_type))["results"] == []


PLAQUE = (*B3_SPOT, "Memorial Plaque", "historic")


def test_sights_are_left_out_when_there_is_a_spot(search):
    assert _names(search(DARK_CAMP, (39.121, -89.999, "Winery", "attraction"))) == ["Dark Camp"]


def test_bortle_4_spot_beats_a_darker_sight(search):
    assert _names(search(PLAQUE, OVERLOOK)) == ["Overlook"]


def test_sight_is_returned_when_there_is_no_spot(search):
    assert _names(search(PLAQUE)) == ["Memorial Plaque"]


def test_builder_ranks_every_spot_type_above_every_sight():
    path = Path(__file__).resolve().parent.parent / "scripts" / "osm_poi_builder.py"
    spec = importlib.util.spec_from_file_location("osm_poi_builder", path)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    ranked = sorted(builder._POI_PRIORITY, key=builder._POI_PRIORITY.get)
    assert set(ranked) == set(ds._POI_TYPE_LABELS)
    assert set(ranked[:len(ds._SPOT_TYPES)]) == ds._SPOT_TYPES


def test_nothing_drivable_returns_nothing(search):
    result = search(FAR_POI)
    assert result["results"] == []
    assert result["best_available"] is None


def test_restricted_dark_poi_does_not_block_the_bortle_4_one(search):
    assert _names(search(DARK_CAMP, OVERLOOK, restricted=[B3_SPOT])) == ["Overlook"]


def test_bortle_4_is_not_offered_to_an_origin_that_is_already_bortle_4(search):
    assert search(OVERLOOK, origin_bortle=4)["results"] == []


@pytest.mark.parametrize("origin_name", ["Toronto, ON", "Tijuana", None])
def test_origins_outside_the_us_keep_raw_pixels(search, origin_name):
    result = search(OVERLOOK, origin_name=origin_name)
    assert result["results"]
    assert not any(c["is_poi"] for c in result["results"])


@pytest.mark.parametrize("name,expected", [
    ("Moab, UT", True), ("Washington, DC", True), ("Toronto, ON", False),
    ("San Juan, PR", False), ("Tijuana", False), ("", False), (None, False),
    (ds._OVER_WATER, False),
])
def test_is_us_settlement(name, expected):
    assert ds._is_us_settlement(name) is expected


def test_cli_suggests_a_wider_radius_when_empty(search, capsys):
    render_report.print_nearby(search(FAR_POI), FormatCtx(ZoneInfo("America/Chicago"), "imperial"))
    assert "Try a wider radius." in capsys.readouterr().out
