"""Where to park: the build-time matcher (scripts/poi_access.py), how the index stores it, and
how find_nearby and the drive times use it. Offline; the maps are a few hand-drawn lines.
"""
import importlib.util
from pathlib import Path

import numpy as np
import pytest

from darkhours import darksky as ds
from darkhours import render_report
from darkhours.format_ctx import FormatCtx

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
_spec = importlib.util.spec_from_file_location("osm_poi_builder", _SCRIPTS / "osm_poi_builder.py")
builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(builder)
access = builder.poi_access

LAT, LON = 34.0, -84.0


def _at(north_miles, east_miles):
    return LAT + north_miles / access._LAT_MILES, LON + east_miles / access._lon_miles(LAT)


def _line(*points):
    return np.array([_at(*p) for p in points])


FAR_ROAD = _line((5, -1), (5, 1))
PLACE = _at(0, 0)


# ── Tag rules ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tags,expected", [
    ({"highway": "residential"}, True),
    ({"highway": "residential", "access": "private"}, False),
    ({"highway": "service"}, True),
    ({"highway": "service", "service": "driveway"}, False),
    ({"highway": "track"}, False),
    ({"highway": "track", "name": "Wildcat Road"}, True),
    ({"highway": "track", "name": "Silver Comet Trail"}, False),
    ({"highway": "track", "motor_vehicle": "yes"}, True),
    ({"highway": "track", "name": "Farm Road", "motor_vehicle": "no"}, False),
    ({"highway": "track", "name": "Main Road", "surface": "dirt"}, False),
    ({"highway": "track", "name": "Forest Road 28", "surface": "gravel"}, True),
    ({"highway": "unclassified", "4wd_only": "yes"}, False),
    ({"highway": "unclassified", "smoothness": "horrible"}, False),
    ({"highway": "service", "smoothness": "very_bad", "tracktype": "grade2"}, True),
    ({"highway": "track", "name": "Gap Road", "smoothness": "very_bad", "tracktype": "grade3"}, False),
    ({"highway": "unclassified", "name": "High Shoals Road", "access": "customers"}, True),
    ({"highway": "service", "service": "driveway", "access": "permissive"}, True),
    ({"highway": "path"}, False),
])
def test_is_drivable(tags, expected):
    assert access.is_drivable(tags) is expected


@pytest.mark.parametrize("tags,expected", [
    ({"amenity": "parking"}, True),
    ({"amenity": "parking", "access": "yes"}, True),
    ({"amenity": "parking", "access": "private"}, False),
    ({"amenity": "parking", "access": "customers"}, False),
    ({"amenity": "cafe"}, False),
    ({"amenity": "parking", "opening_hours": "sunrise-sunset"}, False),
    ({"amenity": "parking", "opening_hours": "Mo-Su 07:00-(sunset+00:30)"}, False),
    ({"amenity": "parking", "opening_hours": "24/7"}, True),
])
def test_is_public_lot(tags, expected):
    assert access.is_public_lot(tags) is expected


@pytest.mark.parametrize("tags,expected", [
    ({"highway": "residential", "access": "private"}, True),
    ({"highway": "service", "motor_vehicle": "no"}, True),
    ({"highway": "service", "access": "private", "motor_vehicle": "yes"}, False),
    ({"highway": "residential"}, False),
    ({"highway": "path", "access": "private"}, False),
])
def test_is_private_road(tags, expected):
    assert access.is_private_road(tags) is expected


def test_lot_pin_moves_onto_the_aisle_through_it():
    aisle = _line((0.01, -1), (0.01, 1))
    m = access.AccessMap([_at(0, 0)], [aisle], [], sizes=[1000], aisles=[aisle])
    assert tuple(m.lots[0]) == pytest.approx(_at(0.01, 0))
    far = access.AccessMap([_at(0, 0)], [aisle], [], sizes=[1000], aisles=[_line((0.1, -1), (0.1, 1))])
    assert tuple(far.lots[0]) == pytest.approx(_at(0, 0))


def _index(name, place, stop):
    return {"names": [name], "lats": [place[0]], "lons": [place[1]], "stops": [(*stop, 0.7, 0)]}


def test_confirmed_stops_are_checked(tmp_path):
    known = tmp_path / "known.json"
    known.write_text('[{"name": "Lookout", "place": [34.25, -84.13], "stop": [34.243, -84.137]}]')

    def check(name, place, stop):
        return builder.check_known_stops(_index(name, place, stop), known)

    place = (34.25, -84.13)
    assert check("Lookout", place, (34.2433, -84.1373)) == []
    assert "Lookout: stop is" in check("Lookout", place, (34.2451, -84.1387))[0]
    assert check("Other", place, place) == ["Lookout: missing"]
    assert check("Moab", (38.57, -109.55), (38.57, -109.55)) == []


def test_lot_on_a_private_road_is_dropped():
    lot = _at(0, 0)
    private, public = _line((0.01, -1), (0.01, 1)), _line((0.5, -1), (0.5, 1))
    assert access.AccessMap([], [public], [], closed_roads=[private]).lot_stop(*lot) is None
    assert access.AccessMap([], [private], [], closed_roads=[public]).lot_stop(*lot)[2:] == (0.0, False)


def test_lot_center_is_inside_an_l_shaped_lot():
    lot = [_at(0, 0), _at(0.1, 0), _at(0.1, 0.02), _at(0.02, 0.02), _at(0.02, 0.1), _at(0, 0.1), _at(0, 0)]
    average = tuple(np.mean(lot, axis=0))
    assert not access._inside(*average, [lot])
    spot = access.lot_center(lot)
    assert access._inside(*spot, [lot])
    assert access._Segments([np.array(lot)]).miles(*spot) > 0.008


@pytest.mark.parametrize("name,expected", [
    ("Indian Seats", True), ("Oz Campground", True), ("#2", False), ("E3", False),
    ("9", False), ("Mile 1.3", False), ("MILE 4", False), ("Mile High Overlook", True),
    ("Overlook (Closed)", False),
])
def test_usable_names(name, expected):
    assert builder._is_usable_name(name) is expected


# ── Matching a place to parking ──────────────────────────────────────────────

def test_place_beside_a_road_is_drive_up():
    m = access.AccessMap([], [_line((0.05, -1), (0.05, 1))], [])
    lat, lon, walk, gated = m.stop_for(*PLACE)
    assert (lat, lon) == pytest.approx(_at(0.05, 0))        # the nearest point on the road
    assert (walk, gated) == (pytest.approx(0.05, abs=0.001), False)


CAMPGROUND = [[_at(-0.4, -0.4), _at(-0.4, 0.4), _at(0.4, 0.4), _at(0.4, -0.4), _at(-0.4, -0.4)]]


LOOP = _line((0.1, -0.3), (0.1, 0.3))
WAY_OUT = _line((0.1, 0), (0.6, 0))


def test_campground_uses_its_largest_lot():
    small, large, outside = _at(0.02, 0), _at(0.3, 0.1), _at(0.55, 0)
    m = access.AccessMap([small, large, outside], [LOOP, WAY_OUT], [LOOP, WAY_OUT],
                         sizes=[400, 1500, 7000])
    stop = m.stop_for(*PLACE, rings=CAMPGROUND)
    assert stop[:2] == pytest.approx(large)
    assert stop[2:] == (0.0, False)


def test_campground_with_only_a_tiny_lot_uses_the_main_lot_just_outside():
    tiny, beach, boat_ramp = _at(0.02, 0), _at(0.45, 0), _at(0.55, 0)
    m = access.AccessMap([tiny, beach, boat_ramp], [LOOP, WAY_OUT], [LOOP, WAY_OUT],
                         sizes=[290, 935, 7000])
    assert m.stop_for(*PLACE, rings=CAMPGROUND)[:2] == pytest.approx(boat_ramp)


def test_lot_across_the_water_is_not_the_campgrounds():
    m = access.AccessMap([_at(0.55, 0)], [LOOP], [LOOP], sizes=[7000])
    assert m.stop_for(*PLACE, rings=CAMPGROUND)[:2] == pytest.approx(_at(0.1, 0))


def test_campground_without_a_lot_uses_its_own_road():
    m = access.AccessMap([_at(-0.6, 0)], [_line((0.1, -0.3), (0.1, 0.3))], [])
    lat, lon, walk, _gated = m.stop_for(*PLACE, rings=CAMPGROUND)
    assert ((lat, lon), walk) == (pytest.approx(_at(0.1, 0)), 0.0)


def test_campground_no_road_reaches_is_dropped():
    m = access.AccessMap([], [_line((0.7, -1), (0.7, 1))], [])
    assert m.stop_for(*PLACE, rings=CAMPGROUND) is None


def test_inside_handles_two_rings():
    rings = [_line((0, 0), (0, 1), (1, 1), (1, 0)), _line((2, 0), (2, 1), (3, 1), (3, 0))]
    assert [access._inside(*_at(*p), rings) for p in ((0.5, 0.5), (2.5, 0.5), (1.5, 0.5))] == [
        True, True, False]


def test_walk_follows_the_trail_not_the_straight_line():
    """The nearest lot in a straight line has the longer trail, so the other one wins."""
    near, far = _at(0.40, 0), _at(-0.45, 0)
    winding = _line((0, 0), (0, 0.8), (0.4, 0.8), (0.4, 0))
    direct = _line((0, 0), (-0.45, 0))
    m = access.AccessMap([near, far], [FAR_ROAD], [winding, direct])
    lat, lon, walk, _gated = m.stop_for(*PLACE)
    assert (lat, lon) == pytest.approx(far)
    assert walk == pytest.approx(0.45, abs=0.01)


def test_no_trail_to_the_lot():
    river_side = access.AccessMap([_at(0.5, 0)], [FAR_ROAD], [])
    assert river_side.stop_for(*PLACE) is None
    close = access.AccessMap([_at(0.2, 0)], [FAR_ROAD], [])
    assert close.stop_for(*PLACE)[2] == pytest.approx(0.2, abs=0.01)


def test_hike_in_place_is_dropped():
    m = access.AccessMap([_at(0.9, 0)], [FAR_ROAD], [_line((0, 0), (0.45, 0.6), (0.9, 0))])
    assert m.stop_for(*PLACE) is None         # 0.9 mi straight, 1.5 mi on the trail


@pytest.mark.parametrize("tags,expected", [
    ({"barrier": "gate"}, "gate"),
    ({"barrier": "gate", "access": "permissive", "motor_vehicle": "designated"}, "gate"),
    ({"barrier": "gate", "access": "private"}, "closed"),
    ({"barrier": "gate", "locked": "yes"}, "closed"),
    ({"barrier": "bollard"}, "blocked"),
    ({"barrier": "cattle_grid"}, None),
    ({}, None),
])
def test_barrier_kind(tags, expected):
    assert access.barrier_kind(tags) == expected


def test_lot_behind_a_gate_is_kept_and_marked():
    lot = _at(0.3, 0)
    m = access.AccessMap([lot], [FAR_ROAD], [_line((0, 0), (0.3, 0))],
                         gated_roads=[_line((0.3, -0.2), (0.3, 0.2))])
    assert m.lot_stop(*lot) == (*lot, 0.0, True)
    lat, lon, walk, gated = m.stop_for(*PLACE)
    assert ((lat, lon), walk, gated) == (pytest.approx(lot), pytest.approx(0.3, abs=0.01), True)


def test_gated_lot_near_an_open_road_is_still_gated():
    """A lot just inside the entrance: the public road is close by, but the gate is between."""
    lot = _at(0.3, 0)
    m = access.AccessMap([lot], [_line((0.34, -1), (0.34, 1))], [],
                         gated_roads=[_line((0.3, -0.2), (0.3, 0.2))])
    assert m.behind_gate(*lot)


def test_open_lot_is_preferred_to_a_closer_gated_one():
    gated_lot, open_lot = _at(0.3, 0), _at(-0.6, 0)
    m = access.AccessMap([gated_lot, open_lot], [_line((-0.6, -1), (-0.6, 1))],
                         [_line((0.3, 0), (0, 0), (-0.6, 0))],
                         gated_roads=[_line((0.3, -0.2), (0.3, 0.2))])
    lat, lon, _walk, gated = m.stop_for(*PLACE)
    assert (lat, lon) == pytest.approx(open_lot)
    assert not gated


@pytest.mark.parametrize("roadside_at,expected", [(0.71, 0.95), (0.3, 0.3)])
def test_real_lot_beats_roadside_spaces_unless_much_farther(roadside_at, expected):
    trail = _line((0, 0), (roadside_at, 0), (0.95, 0))
    m = access.AccessMap([_at(roadside_at, 0), _at(0.95, 0)], [FAR_ROAD], [trail],
                         sizes=[0, 1000])
    assert m.stop_for(*PLACE)[2] == pytest.approx(expected, abs=0.01)


def test_place_near_but_not_on_a_road_uses_a_short_trail_from_a_real_lot():
    lot, trail = _at(0.3, 0), _line((0, 0), (0.3, 0))
    near_road, on_road = _line((-0.08, -1), (-0.08, 1)), _line((0, -1), (0, 1))
    assert access.AccessMap([lot], [near_road], [trail]).stop_for(*PLACE)[2] == pytest.approx(0.3, abs=0.01)
    assert access.AccessMap([lot], [on_road], [trail]).stop_for(*PLACE)[:2] == pytest.approx(PLACE)
    roadside = access.AccessMap([lot], [near_road], [trail], sizes=[0]).stop_for(*PLACE)
    assert roadside[:2] == pytest.approx(_at(-0.08, 0))


def test_roadside_spaces_do_not_beat_the_real_lot_beside_them():
    spaces, lot = _at(0.09, 0), _at(-0.39, 0)
    m = access.AccessMap([spaces, lot], [FAR_ROAD], [_line((0.09, 0), (0, 0), (-0.39, 0))],
                         sizes=[0, 1000])
    assert m.stop_for(*PLACE)[:2] == pytest.approx(lot)


def _rectangle(width_miles, height_miles):
    return [tuple(p) for p in _line((0, 0), (0, width_miles), (height_miles, width_miles),
                                    (height_miles, 0), (0, 0))]


@pytest.mark.parametrize("tags,outline,expected", [
    ({"parking": "street_side"}, _rectangle(0.03, 0.03), 0),
    ({"parking": "surface"}, (), access.MINOR_LOT_M2),
    ({}, _rectangle(0.03, 0.03), 2331),         # 48 x 48 m
])
def test_lot_size(tags, outline, expected):
    assert access.lot_size(tags, outline) == pytest.approx(expected, rel=0.01)


def test_split_cuts_a_way_at_its_gate():
    line = [(0, 0), (0, 1), (0, 2), (0, 3)]
    assert access._split([1, 2, 3, 4], line, {3: "gate"}) == [
        ([1, 2], line[:3], [3]), ([4], line[2:], [3])]
    assert access._split([1, 2], line[:2], {}) == [([1, 2], line[:2], [])]
    assert access._split([1, 3], line[:2], {3: "gate"}) == [([1], line[:2], [3])]


def test_a_gated_neighborhood_is_told_from_a_gated_park(monkeypatch):
    monkeypatch.setattr(access, "NEIGHBORHOOD_STREETS", 3)
    # Pocket 1: three named streets behind a gate. Pocket 2: one street, named twice, and a
    # park road. Pocket 3: three named streets, but in the open.
    label = [1, 1, 1, 2, 2, 2, 3, 3, 3]
    behind = [True] * 6 + [False] * 3
    streets = ["Owl Court", "Fern Lane", "Elm Way", "Park Road", "Park Road", None,
               "Ash Court", "Oak Lane", "Bay Way"]
    assert access._gated_neighborhoods(label, behind, streets).tolist() == [True] * 3 + [False] * 6


def _osm_file(path, streets):
    """A public road, a gate, then `streets` (one residential way each) to a lot at the end."""
    nodes = [(k + 1, 0.0, -0.3 * k) for k in range(7)]
    nodes += [(10 + k, 0.0, -2.5 - 0.5 * k) for k in range(len(streets) + 1)]
    xml = ['<?xml version="1.0"?><osm version="0.6">']
    for ref, north, east in nodes:
        lat, lon = _at(north, east)
        tag = '<tag k="barrier" v="gate"/>' if ref == 10 else ""
        xml.append(f'<node id="{ref}" version="1" lat="{lat:.7f}" lon="{lon:.7f}">{tag}</node>')
    lat, lon = _at(0.02, -2.5 - 0.5 * len(streets))
    xml.append(f'<node id="99" version="1" lat="{lat:.7f}" lon="{lon:.7f}">'
               '<tag k="amenity" v="parking"/></node>')
    ways = [((k + 1, k + 2), "tertiary", None) for k in range(5)] + [((6, 7, 10), "service", None)]
    ways += [((10 + k, 11 + k), "residential", name) for k, name in enumerate(streets)]
    for k, (refs, kind, name) in enumerate(ways):
        nd = "".join(f'<nd ref="{r}"/>' for r in refs)
        tags = f'<tag k="highway" v="{kind}"/>' + (f'<tag k="name" v="{name}"/>' if name else "")
        xml.append(f'<way id="{k + 1}" version="1">{nd}{tags}</way>')
    path.write_text("".join(xml) + "</osm>")
    return str(path), _at(0.02, -2.5 - 0.5 * len(streets))


@pytest.mark.parametrize("streets,kept", [
    (["Owl Court", "Fern Lane", "Elm Way", "Ash Drive"], False),
    (["Park Road", "Park Road", "Lake Road", "Lake Road"], True),
])
def test_lot_in_a_gated_neighborhood_is_left_out(tmp_path, monkeypatch, streets, kept):
    pytest.importorskip("osmium")
    pytest.importorskip("scipy")
    monkeypatch.setattr(access, "MIN_NETWORK_WAYS", 6)     # the public side has 6 ways
    pbf, lot = _osm_file(tmp_path / "t.osm", streets)
    m = access.load_access_map(pbf, [lot])
    stop = m.stop_for(*lot)
    assert (stop is not None) is kept
    if kept:
        assert stop[3] is True


@pytest.mark.parametrize("tags,expected", [
    ({"route": "ferry", "motor_vehicle": "yes"}, True),
    ({"route": "ferry", "motorcar": "yes"}, True),
    ({"route": "ferry", "motor_vehicle": "no"}, False),
    ({"route": "ferry", "motor_vehicle": "no", "motorcar": "yes"}, False),
    ({"route": "ferry"}, False),
    ({"highway": "primary", "motor_vehicle": "yes"}, False),
])
def test_is_car_ferry(tags, expected):
    assert access.is_car_ferry(tags) is expected


def test_a_place_on_a_ferry_island_is_marked():
    island, mainland = _line((0, -0.2), (0, 0.2)), _line((3, -1), (3, 1))
    m = access.AccessMap([], [island, mainland], [], ferry_roads=[island])
    assert m.by_ferry(*_at(0.01, 0)) is True
    assert m.by_ferry(*_at(3.01, 0)) is False
    assert access.AccessMap([], [island], []).by_ferry(*_at(0.01, 0)) is False


def test_a_ferry_docks_at_every_road_near_its_end():
    end = _at(0, 0)
    ferries = [([1, 2], [(2, *end)])]
    near, nearer, far = _at(0.08, 0), _at(0.02, 0), _at(0.2, 0)
    docked = access._dock(ferries, [(10, *near), (11, *nearer), (12, *far)])
    assert docked == [[1, 2, 10, 11]]
    assert access._dock(ferries, []) == [[1, 2]]


def _ferry_file(path, ferry_tags):
    """Six public roads on the mainland, a ferry from their end to a dock just off an island
    road, and a lot at the island road's far end."""
    nodes = [(k + 1, 0.0, -0.3 * k) for k in range(7)]
    nodes += [(20, 0.0, -3.0), (21, 0.0, -3.3), (30, 0.02, -3.0), (31, 0.0, -2.0)]
    xml = ['<?xml version="1.0"?><osm version="0.6">']
    for ref, north, east in nodes:
        lat, lon = _at(north, east)
        xml.append(f'<node id="{ref}" version="1" lat="{lat:.7f}" lon="{lon:.7f}"/>')
    lot = _at(0.02, -3.3)
    xml.append(f'<node id="99" version="1" lat="{lot[0]:.7f}" lon="{lot[1]:.7f}">'
               '<tag k="amenity" v="parking"/></node>')
    ways = [((k + 1, k + 2), {"highway": "tertiary"}) for k in range(6)]
    ways += [((20, 21), {"highway": "tertiary"}), ((7, 31, 30), {"route": "ferry", **ferry_tags})]
    for k, (refs, tags) in enumerate(ways):
        nd = "".join(f'<nd ref="{r}"/>' for r in refs)
        tg = "".join(f'<tag k="{a}" v="{b}"/>' for a, b in tags.items())
        xml.append(f'<way id="{k + 1}" version="1">{nd}{tg}</way>')
    path.write_text("".join(xml) + "</osm>")
    return str(path), lot


@pytest.mark.parametrize("ferry_tags,kept", [({"motor_vehicle": "yes"}, True),
                                             ({"motor_vehicle": "no"}, False)])
def test_a_car_ferry_joins_an_island_to_the_mainland(tmp_path, monkeypatch, ferry_tags, kept):
    pytest.importorskip("osmium")
    pytest.importorskip("scipy")
    monkeypatch.setattr(access, "MIN_NETWORK_WAYS", 6)     # the mainland has 6 ways
    pbf, lot = _ferry_file(tmp_path / "f.osm", ferry_tags)
    m = access.load_access_map(pbf, [lot, _at(0.01, -0.3)])
    stop = m.stop_for(*lot)
    assert (stop is not None) is kept
    if kept:
        assert m.by_ferry(*stop[:2]) is True
        assert m.by_ferry(*_at(0.01, -0.3)) is False


def test_roads_on_a_cut_off_island_do_not_count(monkeypatch):
    pytest.importorskip("scipy")
    monkeypatch.setattr(access, "MIN_NETWORK_WAYS", 3)
    # Ways 0-2 share nodes; way 3 stands alone.
    linked = access._connected_ways(np.array([0, 0, 1, 1, 2, 2, 3, 3]),
                                    np.array([10, 11, 11, 12, 12, 13, 90, 91]), 4)
    assert linked.tolist() == [True, True, True, False]


# ── Index file ───────────────────────────────────────────────────────────────

def _write(path, rows):
    """rows: (cell, lat, lon, name, type, stop)"""
    builder.encode_poi_npz(
        path, [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows],
        [r[3] for r in rows], [builder.POI_TYPE_LABELS.index(r[4]) for r in rows],
        [r[5] for r in rows])
    return path


def _cell(lat, lon):
    import h3
    return h3.str_to_int(h3.latlng_to_cell(lat, lon, 7))


SEATS = (_cell(34.2501, -84.1350), 34.2501, -84.1350, "Lookout", "viewpoint", (34.2451, -84.1387, 0.7149, False))
CAMP = (_cell(34.5, -84.5), 34.5, -84.5, "Roadside Camp", "camp_site", (None, None, 0.0, True))


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_poi_h3_cache", None)
    monkeypatch.setenv("PYNIGHTSKY_POI_H3_PATH", str(_write(tmp_path / "poi.npz", [SEATS, CAMP])))
    return ds._load_poi_h3_index()


def test_parking_survives_the_round_trip(index):
    by_name = {index.names[int(index.name_codes[i])]: ds._parking_fields(index, i) for i in range(2)}
    assert by_name["Lookout"]["walk_miles"] == 0.71
    assert by_name["Lookout"]["park_lat"] == pytest.approx(34.2451, abs=1e-4)
    assert by_name["Lookout"]["gated"] is False
    assert by_name["Roadside Camp"] == {
        "park_lat": None, "park_lon": None, "walk_miles": 0.0, "gated": True, "ferry": False}


def test_ferry_flag_survives_the_round_trip(tmp_path, monkeypatch):
    island = (_cell(41.2, -71.6), 41.2, -71.6, "Island Light", "lighthouse",
              (41.201, -71.601, 0.05, False, True))
    monkeypatch.setattr(ds, "_poi_h3_cache", None)
    monkeypatch.setenv("PYNIGHTSKY_POI_H3_PATH", str(_write(tmp_path / "poi.npz", [island, SEATS])))
    index = ds._load_poi_h3_index()
    flags = {index.names[int(index.name_codes[i])]: ds._parking_fields(index, i)["ferry"]
             for i in range(2)}
    assert flags == {"Island Light": True, "Lookout": False}


def test_index_without_a_ferry_column_still_loads(tmp_path, monkeypatch):
    path = tmp_path / "v1.npz"
    np.savez(path, cells=np.array([1], np.uint64), lats=np.array([34.0], np.float32),
             lons=np.array([-84.0], np.float32), name_codes=np.array([0], np.uint32),
             names_blob=np.frombuffer(b"Old", np.uint8), poi_types=np.array([1], np.uint8),
             stop_lats=np.array([34.01], np.float32), stop_lons=np.array([-84.01], np.float32),
             walk_miles=np.array([0.2], np.float32), gated=np.array([True]))
    assert builder.read_poi_npz(path)["stops"].tolist()[0][3:] == [1.0, 0.0]
    monkeypatch.setattr(ds, "_poi_h3_cache", None)
    monkeypatch.setenv("PYNIGHTSKY_POI_H3_PATH", str(path))
    spot = ds._parking_fields(ds._load_poi_h3_index(), 0)
    assert (spot["gated"], spot["ferry"]) == (True, False)


def test_report_finds_the_parking_for_a_place_you_walk_to(index):
    spot = ds._poi_parking(34.2501, -84.1350)
    assert (spot["lat"], spot["lon"]) == pytest.approx((34.2451, -84.1387), abs=1e-4)
    assert (spot["walk_miles"], spot["gated"]) == (0.71, False)
    assert ds._poi_parking(34.2530, -84.1350) is None       # same cell, not the place itself
    assert ds._poi_parking(34.5, -84.5) is None             # you drive to this one
    assert ds._poi_parking(48.85, 2.35) is None


def test_index_without_parking_data_still_loads(tmp_path, monkeypatch):
    path = tmp_path / "old.npz"
    builder.encode_poi_npz(path, [1], [34.0], [-84.0], ["Old"], [1])
    monkeypatch.setattr(ds, "_poi_h3_cache", None)
    monkeypatch.setenv("PYNIGHTSKY_POI_H3_PATH", str(path))
    index = ds._load_poi_h3_index()
    assert index.stops is None
    assert ds._parking_fields(index, 0) == {
        "park_lat": None, "park_lon": None, "walk_miles": None, "gated": False, "ferry": False}


def test_merge_keeps_the_better_type_and_its_parking(tmp_path):
    parking = (SEATS[0], 34.25, -84.13, "Some Lot", "parking", (34.25, -84.13, 0.0, False))
    a = _write(tmp_path / "a.npz", [parking, CAMP])
    b = _write(tmp_path / "b.npz", [SEATS])
    out = tmp_path / "us.npz"
    assert builder.merge_indexes([a, b], out) == 2
    col = builder.read_poi_npz(out)
    assert sorted(col["names"]) == ["Lookout", "Roadside Camp"]
    assert col["stops"][col["names"].index("Lookout")] == pytest.approx(
        [34.2451, -84.1387, 0.71, 0, 0], abs=1e-4)


# ── Results ──────────────────────────────────────────────────────────────────

def test_drive_times_go_to_the_parking_spot(monkeypatch):
    routed, cached = [], []
    monkeypatch.setattr(ds.cache, "get", lambda key: None)
    monkeypatch.setattr(ds.cache, "set", lambda key, *_a, **_k: cached.append(key))
    monkeypatch.setattr(ds, "_georoutes", lambda: object())
    monkeypatch.setattr(ds._cb, "allow", lambda _name: True)
    monkeypatch.setattr(ds._cb, "on_success", lambda _name: None)
    monkeypatch.setattr(ds._ph, "record", lambda *_a: None)
    monkeypatch.setattr(ds, "_aws_route_one",
                        lambda _c, _a, _b, lat, lon: routed.append((lat, lon)) or (40, 27, [], None))
    walk_in = {"is_poi": True, "lat": 1.0, "lon": 2.0, "park_lat": 1.5, "park_lon": 2.5}
    drive_up = {"is_poi": True, "lat": 3.0, "lon": 4.0, "park_lat": None, "park_lon": None}
    ds._aws_drive_times(0.0, 0.0, [walk_in, drive_up])
    assert sorted(routed) == [(1.5, 2.5), (3.0, 4.0)]
    assert sorted(cached) == [ds._drive_cache_key(0.0, 0.0, 1.5, 2.5),
                              ds._drive_cache_key(0.0, 0.0, 3.0, 4.0)]


@pytest.mark.parametrize("walk,units,expected", [
    (0.71, "imperial", " (0.7 mi walk)"), (0.71, "si", " (1.1 km walk)"),
    (0.05, "imperial", ""), (None, "imperial", ""),
])
def test_cli_shows_the_walk(walk, units, expected):
    assert render_report._walk_note({"walk_miles": walk}, FormatCtx(None, units)) == expected
