"""Lake filtering: no search result in open water, shorelines and islands kept.

Offline. Uses the committed cache/lake_mask.npz and cache/osm_pois.npz, plus small synthetic
lakes for the builder (scripts/build_lake_mask.py).
"""
import importlib.util
from pathlib import Path

import numpy as np
import pytest

from darkhours import darksky as ds

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _script(name):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


build_lake_mask = _script("build_lake_mask")
osm_poi_builder = _script("osm_poi_builder")

OPEN_WATER = {
    "Lake Michigan off Chicago": (41.9104, -87.5188),
    "Lake Michigan off Gary": (41.7354, -87.3688),
    "Kate Kelly Shipwreck": (42.7833, -87.7323),
    "Lake Erie off Cleveland": (41.5438, -81.7188),
    "Lake Superior": (47.5, -87.5),
    "Great Salt Lake": (41.1, -112.5),
    "Lake Tahoe": (39.1, -120.04),
    "Lake Lanier arm": (34.16875, -84.05625),
    "Lake Lanier near shore": (34.17292, -84.05625),    # cell is part land, center is water
    "Lake Allatoona": (34.13542, -84.62292),            # 36 km² reservoir
    "Lake Victoria": (-1.0, 33.0),
}
LAND = {
    "Indiana Dunes shoreline": (41.66, -87.05),
    "Sleeping Bear Dunes shoreline": (44.88, -86.06),
    "Whitefish Point shoreline": (46.7707, -84.9567),
    "Mackinac Island": (45.86, -84.63),
    "Isle Royale": (48.0, -88.9),
    "South Bass Island": (41.65, -82.82),
    "Washington Island": (45.38, -86.92),
    "Antelope Island": (40.96, -112.21),
    "Wizard Island": (42.938, -122.147),
    "Denver": (39.7392, -104.9903),
}
SALT_FLATS = {
    "Bonneville Salt Flats": (40.78, -113.83),
    "Sevier Lake": (38.93, -113.13),
    "Lake Eyre": (-28.4, 137.3),
    "Salar de Uyuni": (-20.2, -67.6),
}


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    monkeypatch.setattr(ds, "_lake_mask_cache", None)
    monkeypatch.setattr(ds, "_poi_h3_cache", None)
    monkeypatch.setattr(ds, "_HAS_GLM", False)      # ocean mask: ~933 MB, not under test


def _dark_search(lat, lon, radius_miles=20, poi_index=None):
    """Extract candidates from an all-dark raster on the real VIIRS pixel grid."""
    dlat, dlon = ds._deg_deltas(radius_miles + 2, lat)
    row0, col0 = round((75.0 - lat - dlat) * 240), round((lon - dlon + 180.0) * 240)
    rows, cols = round(2 * dlat * 240), round(2 * dlon * 240)
    lat_grid, lon_grid = np.meshgrid(
        75.0 - (row0 + np.arange(rows) + 0.5) / 240,
        -180.0 + (col0 + np.arange(cols) + 0.5) / 240, indexing="ij")
    return ds._extract_dark_sky_candidates(
        np.full((rows, cols), 0.124), None,
        lat - dlat, lat + dlat, lon - dlon, lon + dlon, lat, lon, radius_miles,
        dark_threshold=3, poi_index=poi_index, lat_grid=lat_grid, lon_grid=lon_grid)


# ── The committed mask ───────────────────────────────────────────────────────

@pytest.mark.parametrize("name", OPEN_WATER)
def test_open_water_is_masked(name):
    assert bool(ds._load_lake_mask().contains(*OPEN_WATER[name]))


@pytest.mark.parametrize("name", [*LAND, *SALT_FLATS])
def test_shoreline_island_and_salt_flat_are_not_masked(name):
    assert not bool(ds._load_lake_mask().contains(*{**LAND, **SALT_FLATS}[name]))


def test_contains_handles_arrays_and_off_grid_points():
    mask = ds._load_lake_mask()
    lats = np.array([[41.9104, 39.7392], [89.0, -89.0]])
    lons = np.array([[-87.5188, -104.9903], [0.0, 0.0]])
    assert mask.contains(lats, lons).tolist() == [[True, False], [False, False]]
    assert mask.contains(np.array([]), np.array([])).size == 0


# ── Raw-pixel results ────────────────────────────────────────────────────────

def test_chicago_raw_pixels_are_all_on_land(monkeypatch):
    chicago = (41.8781, -87.6298)
    mask = ds._load_lake_mask()
    found = _dark_search(*chicago)
    assert found
    assert not mask.contains([c["lat"] for c in found], [c["lon"] for c in found]).any()

    # The same search without the mask does return lake pixels, so the check above can fail.
    monkeypatch.setattr(ds, "_lake_mask_cache", ds._LAKE_MASK_UNAVAILABLE)
    before = _dark_search(*chicago)
    assert mask.contains([c["lat"] for c in before], [c["lon"] for c in before]).any()


@pytest.mark.parametrize("lat,lon", [LAND["Mackinac Island"], LAND["Indiana Dunes shoreline"]])
def test_island_and_shoreline_pixels_are_still_returned(lat, lon):
    nearest = min(c["distance_miles"] for c in _dark_search(lat, lon, radius_miles=5))
    assert nearest < 0.5


def test_search_with_only_lake_pixels_returns_nothing():
    assert _dark_search(43.5, -87.0, radius_miles=5) == []


def test_missing_mask_falls_back_to_unfiltered(monkeypatch):
    monkeypatch.setenv("PYNIGHTSKY_LAKE_MASK_PATH", "/nonexistent/lake_mask.npz")
    assert ds._load_lake_mask() is None
    assert ds._lake_mask_cache is ds._LAKE_MASK_UNAVAILABLE
    assert _dark_search(43.5, -87.0, radius_miles=5)


# ── POI results ──────────────────────────────────────────────────────────────

def test_shipwreck_is_not_offered_from_milwaukee():
    found = _dark_search(43.0389, -87.9065, poi_index=ds._load_poi_h3_index())
    assert found and all(c["is_poi"] for c in found)
    assert "Kate Kelly Shipwreck" not in {c["name"] for c in found}


def test_index_keeps_shoreline_and_car_ferry_island_places():
    index = ds._load_poi_h3_index()
    names = {index.names[int(c)] for c in index.name_codes}
    assert {"Goose Egg Island", "Perry's Lookout", "Kewaunee Pierhead Light",
            "Block Island North Light"} <= names
    assert not {"Kate Kelly Shipwreck", "Stannard Rock Lighthouse"} & names     # open water
    # Islands no car ferry serves: kept by the lake mask, left out for want of a road.
    assert not {"Tookers Island", "Singer Castle", "Granite Island Lighthouse",
                "Rattlesnake Island Lighthouse"} & names


@pytest.mark.parametrize("name,lat,lon,dropped", [
    ("Kate Kelly Shipwreck", 42.7833, -87.7323, True),
    ("Stannard Rock Lighthouse", 47.1832, -87.2253, True),
    ("McLaren Campground", 44.9888, -74.9670, False),       # lake cell, land < 1 km away
    ("Breakwater Light", 46.5741, -87.3746, False),
    ("Singer Castle", 44.4522, -75.8122, False),            # listed island
    ("Rattlesnake Island Lighthouse", 41.6797, -82.8467, False),
    ("Mackinac Island", 45.86, -84.63, False),
])
def test_poi_builder_open_water_rule(name, lat, lon, dropped):
    mask = ds._load_lake_mask()
    assert osm_poi_builder._in_open_water(lat, lon, name, mask) is dropped
    assert osm_poi_builder._in_open_water(lat, lon, name, None) is False


# ── The mask builder ─────────────────────────────────────────────────────────

def _box(west, south, east, north):
    return np.array([(west, south), (west, north), (east, north), (east, south), (west, south)])


def _cells(rings):
    starts, lengths = build_lake_mask.rasterize(rings)
    return {(int(s) // 86400, int(s) % 86400 + k) for s, n in zip(starts, lengths) for k in range(n)}


def test_rasterize_keeps_cells_centered_on_water_and_leaves_the_island_out():
    cell = 1 / 240
    # A lake 10 x 10 cells, offset by 0.4 of a cell, with an island on one cell center.
    west, north = -90.0 + 0.4 * cell, 45.0 - 0.4 * cell
    lake = _box(west, north - 10 * cell, west + 10 * cell, north)
    island = _box(-90.0 + 5.2 * cell, 45.0 - 5.8 * cell, -90.0 + 5.8 * cell, 45.0 - 5.2 * cell)
    row, col = 30 * 240, 90 * 240
    inner = {(row + r, col + c) for r in range(10) for c in range(10)}
    assert _cells([lake]) == inner
    assert _cells([lake, island]) == inner - {(row + 5, col + 5)}


def test_merge_runs_joins_overlaps_but_not_rows():
    w = build_lake_mask.WIDTH
    starts, lengths = build_lake_mask.merge_runs(
        np.array([w, 10, 12, w - 5]), np.array([3, 5, 10, 5]))
    assert list(zip(starts.tolist(), lengths.tolist())) == [(10, 12), (w - 5, 5), (w, 3)]


def test_encode_load_roundtrip(tmp_path, monkeypatch):
    starts, lengths = build_lake_mask.rasterize([_box(-90.0, 44.0, -89.0, 45.0)])
    path = tmp_path / "lake_mask.npz"
    build_lake_mask.encode_lake_npz(path, starts, lengths)
    monkeypatch.setenv("PYNIGHTSKY_LAKE_MASK_PATH", str(path))
    mask = ds._load_lake_mask()
    assert mask.contains([44.5, 44.5, 43.9], [-89.5, -88.9, -89.5]).tolist() == [True, False, False]


def test_select_lakes_skips_small_shallow_and_listed_dry_lakes():
    #                 lake   small  flat   listed  playa  reservoir
    ids = np.array([1, 2, 3, 793, 4, 5])
    areas = np.array([500.0, 5.0, 500.0, 486.5, 20.0, 20.0])
    depths = np.array([10.0, 10.0, 0.3, 6.0, 2.0, 2.0])
    types = np.array([1, 1, 1, 1, 1, 2])
    assert build_lake_mask.select_lakes(ids, areas, depths, types).tolist() == [
        True, False, False, False, False, True]
