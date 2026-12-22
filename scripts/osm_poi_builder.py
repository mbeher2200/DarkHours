"""
Build a compact H3 index of *routable* OpenStreetMap POIs for the DarkHours "nearby"
search. The output (cache/osm_pois.npz, a few MB) lets find_nearby surface dark sky that
sits on an established, reachable place — a parking lot, viewpoint, campsite, or rest area —
instead of a raw, often-unreachable wilderness pixel. Each POI carries its true coordinate
(so AWS routing snaps to a real road) and an offline name (so no reverse-geocode is needed).

POI types extracted (node OR area), name tag required. See POI_TYPE_LABELS for the full
set — parking/viewpoint/camp_site/rest_area/caravan_site/picnic_site/ranger_station/
observatory/attraction/information/tourism/pier/lighthouse/tower/summer_camp/sports_centre/
stadium/track/playground/pitch/firepit/dog_park/disc_golf_course/bandstand/beach_resort/
amusement_arcade/historic — across the amenity/tourism/highway/man_made/leisure/historic keys.

Four build-time filters keep the index lean and reachable despite the broad tag set:
  - junk-name / closed (`_is_usable_name`, `_is_open`) drop unusable or decommissioned POIs;
  - a DARK PREFILTER drops any POI in a Bortle > 4 area (it could never be a result), using
    the local light-pollution grids — so bright urban POIs cost nothing;
  - an OPEN-WATER filter drops any POI more than ~1 km out on a lake (reef lights,
    shipwrecks), using cache/lake_mask.npz;
  - an ACCESS filter (poi_access.py) finds where to park for each POI and drops the ones with
    no public road or lot in reach. The parking spot is stored with the POI.

--- GETTING THE SOURCE DATA ---

Geofabrik state extracts (.osm.pbf). Either drop them in the gitignored Temp/ directory, or
let scripts/update_pois.sh download the latest. Used at BUILD TIME ONLY. Build one state at a
time: the access filter holds a file's node locations in memory.

--- DEPENDENCIES ---

    pip install -r requirements-build.txt   # provides osmium (pyosmium) + h3

--- USAGE ---

    python scripts/osm_poi_builder.py Temp/georgia-latest.osm.pbf --out Temp/georgia.npz
    python scripts/osm_poi_builder.py --merge Temp/*.npz
    # output → cache/osm_pois.npz  (committed via a .gitignore exception; images COPY it)

    python scripts/osm_poi_builder.py --prune-lakes
    # re-applies the open-water filter to the existing cache/osm_pois.npz (no .pbf needed)

--- LICENSE / ATTRIBUTION ---

Source data © OpenStreetMap contributors, licensed ODbL. The derived index in
cache/osm_pois.npz is a derivative database under ODbL — keep the attribution
"© OpenStreetMap contributors" visible in the app. See docs/OSM_POI_INDEX.md.

--- RUNTIME LOOKUP ---

Loaded once per process via darksky._load_poi_h3_index; intersected with the dark-sky
mask in _extract_dark_sky_candidates (bbox prefilter → raster-pixel test). See
docs/OSM_POI_INDEX.md.
"""

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

import h3
import numpy as np

# osmium (pyosmium) is a BUILD-only dependency (requirements-build.txt), not installed in
# the test/runtime envs. Import it lazily so this module is still importable for its pure
# helpers (encode_poi_npz, POI_TYPE_LABELS, _classify) — e.g. from tests/test_poi_index.py.
try:
    import osmium
except ImportError:
    osmium = None

try:
    import poi_access
except ImportError:         # loaded by path (tests), so scripts/ is not on sys.path
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import poi_access

RESOLUTION = 7   # ~5 km hex — matches the PAD-US index; used for build-time dedup
OUT_DIR    = "cache"
OUT_FILE   = os.path.join(OUT_DIR, "osm_pois.npz")
KNOWN_STOPS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poi_known_stops.json")

# Keys whose objects we inspect (C++ pre-filter; exact-key match excludes lifecycle
# prefixes like disused:amenity).
_KEYFILTER_KEYS = ("amenity", "tourism", "highway", "man_made", "leisure", "historic")

# Build-time dark prefilter: find_nearby's dark threshold is always Bortle <= 3, so a POI
# in a brighter area can NEVER surface. Drop those at build time (with a +1 margin) so the
# committed index holds only usable, dark-located POIs regardless of how broad the tag set
# is. Needs the local light-pollution grids; if they're unavailable we keep everything.
DARK_KEEP_BORTLE = 4

# Open-water filter: a POI is dropped when every lake-mask cell within this distance is lake.
# Piers, near-shore lights and most small-island campgrounds are closer to land than this.
OPEN_WATER_KM = 1.0
# POIs that pass that test but stand on islands too small for the lake mask.
_ISLAND_POIS = frozenset({
    "Singer Castle", "Granite Island Lighthouse", "Gull Rock Lighthouse",
    "Skillagalee Island (Ile Aux Galets) Lighthouse", "Ballast Island Light Tower",
    "Rattlesnake Island Lighthouse", "Round Island (St. Mary's River) Lighthouse",
})

# poi_type code = index into this tuple (stored as uint8). Existing indices are a stored
# contract (the .npz, darksky._POI_TYPE_LABELS, and the frontend all mirror this order);
# changing it requires rebuilding the .npz and re-syncing those three.
POI_TYPE_LABELS = (
    "parking", "viewpoint", "camp_site", "rest_area",                       # 0-3
    "caravan_site", "picnic_site", "ranger_station", "observatory", "attraction",  # 4-8
    "information", "tourism", "pier", "lighthouse", "tower",                # 9-13
    "summer_camp", "firepit", "beach_resort", "historic",                  # 14-17
)

# Dedup priority when several POIs share one H3 cell: keep the better astro destination.
# Lower rank wins. The first ten are darksky._SPOT_TYPES, somewhere to set up; the rest are
# sights, so one of those never hides a spot.
_POI_PRIORITY = {
    "observatory": 0, "viewpoint": 1, "lighthouse": 2, "tower": 3, "camp_site": 4,
    "caravan_site": 5, "picnic_site": 6, "rest_area": 7, "pier": 8, "parking": 9,
    "summer_camp": 10, "firepit": 11, "ranger_station": 12, "beach_resort": 13,
    "information": 14, "historic": 15, "attraction": 16, "tourism": 17,
}

# historic=* values folded into a single "historic" type (historic=tower → "tower" above).
_HISTORIC_VALUES = {
    "yes", "temple", "tank", "stone", "ruins", "monument",
    "memorial", "house", "district", "castle", "building",
}


def _classify(tags) -> "str | None":
    """Return the POI type for an object's tags, or None if it is not one we index.

    Checked high-signal first so an object carrying several tags (e.g. a viewpoint also
    tagged tourism=attraction) is classified as the more specific destination; generic
    catch-alls (attraction, tourism=yes, historic) are checked last. man_made=tower is
    kept ONLY for tower:type=observation — broadcast/comms masts aren't destinations.
    """
    mm = tags.get("man_made")
    if mm == "observatory":
        return "observatory"
    if mm == "lighthouse":
        return "lighthouse"
    if mm == "pier":
        return "pier"
    if (mm == "tower" and tags.get("tower:type") == "observation") \
            or tags.get("historic") == "tower":
        return "tower"

    t = tags.get("tourism")
    if t == "viewpoint":
        return "viewpoint"
    if t == "camp_site":
        return "camp_site"
    if t == "caravan_site":
        return "caravan_site"
    if t == "picnic_site":
        return "picnic_site"
    if t == "information":
        return "information"

    if tags.get("highway") == "rest_area":
        return "rest_area"

    a = tags.get("amenity")
    if a == "ranger_station":
        return "ranger_station"

    le = tags.get("leisure")
    if le in ("summer_camp", "firepit", "beach_resort"):
        return le

    if a == "parking":
        return "parking"

    # Generic catch-alls last.
    if t == "attraction":
        return "attraction"
    if t == "yes":
        return "tourism"
    if tags.get("historic") in _HISTORIC_VALUES:
        return "historic"
    return None


_MILE_MARKER = re.compile(r"^(mile|mm|mp|milepost)\s*#?\s*[\d.]+$", re.IGNORECASE)


def _is_usable_name(name: str) -> bool:
    """Reject junk names that aren't a useful display label: '9', '#2', 'E3', 'Mile 1.3',
    '(Closed)'."""
    nm = name.strip()
    if sum(ch.isalpha() for ch in nm) < 3 or _MILE_MARKER.match(nm):
        return False
    low = nm.lower()
    return not ("unknown" in low or "unnamed" in low or "closed" in low)


def _is_open(tags) -> bool:
    """Drop access-restricted or decommissioned POIs (lifecycle-prefixed tags like
    `disused:amenity=…` are already excluded by the KeyFilter, which matches exact keys)."""
    if tags.get("access") in ("no", "private"):
        return False
    # Scout camps and group-only sites are not open to a visitor who turns up.
    if tags.get("scout") == "yes" or tags.get("group_only") == "yes":
        return False
    if poi_access.closes_at_sunset(tags):
        return False
    return not (tags.get("disused") or tags.get("abandoned"))


def _engine():
    """darkhours.darksky, importable when this file runs as a script (scripts/ is on
    sys.path then, not the repo root)."""
    _repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _repo not in sys.path:
        sys.path.insert(0, _repo)
    from darkhours import darksky
    return darksky


def _in_open_water(lat: float, lon: float, name: str, mask) -> bool:
    """True when the point is on a lake with no land within OPEN_WATER_KM.

    `mask` is a darksky._LakeMask, or None (then nothing is dropped).
    """
    if mask is None or name in _ISLAND_POIS or not bool(mask.contains(lat, lon)):
        return False
    cell_km = 111.2 / mask.per_deg
    lon_km = cell_km * math.cos(math.radians(lat))
    n_r, n_c = math.ceil(OPEN_WATER_KM / cell_km), math.ceil(OPEN_WATER_KM / lon_km)
    # Position inside the point's own cell, then the gap from there to each nearby cell.
    y = (mask.north - lat) * mask.per_deg % 1.0
    x = (lon - mask.west) * mask.per_deg % 1.0
    dr, dc = np.mgrid[-n_r:n_r + 1, -n_c:n_c + 1]
    gap_y = np.maximum(np.maximum(dr - y, y - dr - 1), 0) * cell_km
    gap_x = np.maximum(np.maximum(dc - x, x - dc - 1), 0) * lon_km
    near = np.hypot(gap_x, gap_y) <= OPEN_WATER_KM
    return bool(mask.contains(lat - dr[near] / mask.per_deg, lon + dc[near] / mask.per_deg).all())


_lookup_fn = None   # cached darksky.lookup (None until first use / if rasters absent)
_dark_lookup_ok = True


def _bortle_at(lat: float, lon: float) -> "int | None":
    """Bortle class at (lat, lon) via the engine's own lookup, or None if the local
    light-pollution grids aren't available (then the caller keeps the POI)."""
    global _lookup_fn, _dark_lookup_ok
    if not _dark_lookup_ok:
        return None
    if _lookup_fn is None:
        try:
            _ds = _engine()
            _lookup_fn = _ds.lookup
            if _ds.lookup(0.0, 0.0) is None and _ds.lookup(39.0, -105.0) is None:
                # Grids genuinely unavailable (both ocean and a known-land point return None).
                _dark_lookup_ok = False
                return None
        except Exception:
            _dark_lookup_ok = False
            return None
    try:
        info = _lookup_fn(lat, lon)
    except Exception:
        return None
    return None if info is None else info.get("bortle_class")


def _area_center(area) -> "tuple[float, float] | None":
    """Representative center of an area = mean of its outer-ring vertices.

    A simple vertex mean is enough for a routable anchor (we snap to a road anyway) and
    avoids a shapely dependency. Returns None if no usable ring geometry is present.
    """
    sum_lat = sum_lon = 0.0
    n = 0
    for ring in area.outer_rings():
        for node_ref in ring:
            try:
                sum_lat += node_ref.lat
                sum_lon += node_ref.lon
                n += 1
            except osmium.InvalidLocationError:
                continue
    if n == 0:
        return None
    return sum_lat / n, sum_lon / n


def encode_poi_npz(out_path, cells, lats, lons, names, poi_types, stops=None) -> dict:
    """Write the columnar .npz. Inputs are parallel sequences (one entry per cell):
    `cells` uint64-able, `lats`/`lons` floats, `names` strings, `poi_types` uint8 codes.
    `stops` is one (lat, lon, walk_miles, gated, ferry) per entry from poi_access; lat and lon
    are None (or NaN) when you can drive to the POI itself; ferry may be left off (False).
    Omitted entirely when None.
    Sorts ascending by cell (the reader binary-search-guards) and dictionary-encodes names
    (mirrors scripts/convert_padus_parquet_to_npz.encode_padus_npz). Returns a stats dict.
    """
    cells = np.asarray(cells, dtype=np.uint64)
    lats = np.asarray(lats, dtype=np.float32)
    lons = np.asarray(lons, dtype=np.float32)
    poi_types = np.asarray(poi_types, dtype=np.uint8)
    names = ["" if n is None else str(n) for n in names]
    extra = {}
    if stops is not None:
        table = np.array([(*s, 0)[:5] for s in stops], dtype=np.float32).reshape(-1, 5)
        table[:, 2] = np.round(table[:, 2], 2)                      # None → NaN above
        extra = {"stop_lats": table[:, 0], "stop_lons": table[:, 1], "walk_miles": table[:, 2],
                 "gated": table[:, 3] == 1, "ferry": table[:, 4] == 1}

    # Sort all columns ascending by cell so the runtime loader can np.searchsorted.
    if cells.size and not bool(np.all(cells[:-1] <= cells[1:])):
        order = np.argsort(cells, kind="stable")
        cells = cells[order]
        lats = lats[order]
        lons = lons[order]
        poi_types = poi_types[order]
        names = [names[i] for i in order]
        extra = {k: v[order] for k, v in extra.items()}

    # Dictionary-encode names: sorted unique + a uint32 code per cell; reader splits blob.
    uniq = sorted(set(names))
    code_of = {n: i for i, n in enumerate(uniq)}
    name_codes = np.fromiter((code_of[n] for n in names), dtype=np.uint32, count=len(names))
    names_blob = np.frombuffer("\x00".join(uniq).encode("utf-8"), dtype=np.uint8)

    np.savez_compressed(
        out_path, cells=cells, lats=lats, lons=lons,
        name_codes=name_codes, names_blob=names_blob, poi_types=poi_types, **extra,
    )
    return {"cells": int(cells.size), "unique_names": len(uniq)}


def read_poi_npz(path) -> dict:
    """Columns of an index file, with `names` decoded and `stops` as an (n, 5) array or None:
    stop lat, stop lon, walk miles, gated, ferry."""
    with np.load(path) as npz:
        col = {k: npz[k] for k in npz.files}
    uniq = col["names_blob"].tobytes().decode("utf-8").split("\x00")
    col["names"] = [uniq[c] for c in col["name_codes"]]
    if "stop_lats" in col:
        col.setdefault("ferry", np.zeros(col["stop_lats"].size, dtype=bool))
        col["stops"] = np.column_stack(
            [col[k] for k in ("stop_lats", "stop_lons", "walk_miles", "gated", "ferry")])
    else:
        col["stops"] = None
    return col


def check_known_stops(col: dict, path: str = KNOWN_STOPS) -> list:
    """Compare an index with the stops people have confirmed (scripts/poi_known_stops.json).

    Returns a line per mismatch. A place is checked only if this index covers it, so a
    single-state build does not report the others.
    """
    with open(path) as f:
        known = json.load(f)
    lats, lons = np.asarray(col["lats"], float), np.asarray(col["lons"], float)
    problems = []
    for item in known:
        (lat, lon), stop = item["place"], item["stop"]
        near = np.hypot((lats - lat) * 69.05, (lons - lon) * 69.17 * math.cos(math.radians(lat)))
        if not near.size or near.min() > 25:
            continue
        rows = [i for i in np.flatnonzero(near < 1) if col["names"][i] == item["name"]]
        if not rows:
            problems.append(f"{item['name']}: missing")
            continue
        i = rows[0]
        at = col["stops"][i][:2] if col["stops"][i][0] == col["stops"][i][0] else (lats[i], lons[i])
        miles = math.hypot((at[0] - stop[0]) * 69.05,
                           (at[1] - stop[1]) * 69.17 * math.cos(math.radians(lat)))
        if miles > 0.06:
            problems.append(f"{item['name']}: stop is {miles:.2f} mi from the confirmed one")
    return problems


def merge_indexes(paths, out_path: str = OUT_FILE) -> int:
    """Combine per-state index files. A cell present in several keeps the best POI type."""
    best: dict = {}
    for path in paths:
        col = read_poi_npz(path)
        if col["stops"] is None:
            raise ValueError(f"{path} has no parking data; rebuild it from a .pbf")
        for row in zip(col["cells"].tolist(), col["lats"], col["lons"], col["names"],
                       col["poi_types"].tolist(), col["stops"]):
            rank = _POI_PRIORITY[POI_TYPE_LABELS[row[4]]]
            if row[0] not in best or rank < best[row[0]][0]:
                best[row[0]] = (rank, *row[1:])
    rows = list(best.items())
    encode_poi_npz(out_path, [c for c, _ in rows], [r[1] for _, r in rows],
                   [r[2] for _, r in rows], [r[3] for _, r in rows], [r[4] for _, r in rows],
                   [r[5] for _, r in rows])
    return len(rows)


def prune_open_water(path: str = OUT_FILE) -> list:
    """Drop open-water POIs from an existing index in place. Returns the dropped names."""
    mask = _engine()._load_lake_mask()
    if mask is None:
        sys.exit("cache/lake_mask.npz not found — run scripts/build_lake_mask.py first")
    col = read_poi_npz(path)
    names = col["names"]
    drop = np.array([_in_open_water(float(la), float(lo), nm, mask)
                     for la, lo, nm in zip(col["lats"], col["lons"], names)], dtype=bool)
    keep = ~drop
    encode_poi_npz(path, col["cells"][keep], col["lats"][keep], col["lons"][keep],
                   [n for n, k in zip(names, keep) if k], col["poi_types"][keep],
                   None if col["stops"] is None else col["stops"][keep])
    return [n for n, d in zip(names, drop) if d]


def _filter_to_small_pbf(pbf_path: str, small_path: str) -> int:
    """Pass 1: stream the (multi-GB) source, keep only named POIs of our types, and write
    them — plus the child nodes their geometry needs (ForwardReferenceWriter's default
    back-references) — to a tiny intermediate .pbf. No node-location cache here, so this
    stays memory-bounded on the full US extract. Returns the count of POI objects written.
    """
    n_written = 0
    with osmium.ForwardReferenceWriter(
        small_path, ref_src=pbf_path, overwrite=True, forward_relation_depth=0,
    ) as writer:
        fp = osmium.FileProcessor(pbf_path).with_filter(
            osmium.filter.KeyFilter(*_KEYFILTER_KEYS))
        for obj in fp:
            t = obj.tags
            name = t.get("name")
            if (_classify(t) is None or not name
                    or not _is_usable_name(name) or not _is_open(t)):
                continue
            writer.add(obj)
            n_written += 1
            if n_written % 100_000 == 0:
                print(f"    … {n_written:,} POIs filtered", flush=True)
    return n_written


def _rings(area) -> list:
    """The area's outer rings, as lists of (lat, lon)."""
    rings = [[(n.lat, n.lon) for n in ring if n.location.valid()] for ring in area.outer_rings()]
    return [r for r in rings if len(r) > 3]


def build_index(pbf_path: str, out_file: str = OUT_FILE) -> None:
    if osmium is None:
        sys.exit("osmium (pyosmium) is required to build the index — "
                 "pip install -r requirements-build.txt")
    # One intermediate per output, so two states can build at the same time.
    small_path = os.path.join("Temp", f"{Path(out_file).stem}_filtered.osm.pbf")
    os.makedirs("Temp", exist_ok=True)
    print(f"Pass 1: filtering POIs from {pbf_path} → {small_path} …", flush=True)
    n_written = _filter_to_small_pbf(pbf_path, small_path)
    print(f"  Wrote {n_written:,} POI objects (+ referenced nodes) to the intermediate pbf",
          flush=True)

    # Pass 2: the small file fits in memory, so assemble areas + resolve node locations here.
    print("Pass 2: assembling geometry and indexing to H3 …", flush=True)
    fp = (
        osmium.FileProcessor(small_path)
        .with_locations()
        .with_areas()
        .with_filter(osmium.filter.KeyFilter(*_KEYFILTER_KEYS))
    )

    lake_mask = _engine()._load_lake_mask()
    if lake_mask is None:
        print("  cache/lake_mask.npz not found — open-water filter skipped")

    kept: list = []     # (priority, lat, lon, name, type_code, rings)
    n_seen = 0
    n_named = 0
    n_bright = 0
    n_water = 0
    for obj in fp:
        # Skip the raw ways that with_areas() re-emits as areas (avoid double counting);
        # standalone tagged nodes and assembled areas carry the tags we need.
        if obj.is_way():
            continue
        ptype = _classify(obj.tags)
        if ptype is None:
            continue
        n_seen += 1
        name = obj.tags.get("name")
        if not name or not _is_usable_name(name) or not _is_open(obj.tags):
            continue
        rings: list = []
        if obj.is_node():
            lat, lon = obj.lat, obj.lon
        elif obj.is_area():
            center = _area_center(obj)
            if center is None:
                continue
            lat, lon = center
            rings = _rings(obj)
        else:
            continue

        if _in_open_water(lat, lon, name, lake_mask):
            n_water += 1
            continue

        # Dark prefilter: a POI in a Bortle > DARK_KEEP_BORTLE area can never be a result.
        bortle = _bortle_at(lat, lon)
        if bortle is not None and bortle > DARK_KEEP_BORTLE:
            n_bright += 1
            continue
        n_named += 1
        name = re.sub(r"\s*;\s*", ", ", name.strip())       # OSM joins several names with ";"
        kept.append((_POI_PRIORITY[ptype], lat, lon, name, POI_TYPE_LABELS.index(ptype), rings))

    print("Pass 3: finding parking for each POI …", flush=True)
    access = poi_access.load_access_map(pbf_path, [(k[1], k[2]) for k in kept])
    # cell → (priority, lat, lon, name, type_code, stop). One POI per H3 cell: best type wins
    # among those you can reach, so an unreachable POI never hides a reachable one.
    best: dict[int, tuple] = {}
    n_walk = n_gated = n_ferry = n_unreachable = 0
    for rank, lat, lon, name, code, rings in kept:
        ptype = POI_TYPE_LABELS[code]
        if ptype == "parking":
            stop = access.lot_stop(lat, lon, rings[0] if rings else ())
        else:
            stop = access.stop_for(lat, lon, rings, poi_access.RV_PARK_MILES
                                   if ptype == "caravan_site" else poi_access.DRIVE_UP_MILES)
        if stop is None:
            n_unreachable += 1
            continue
        stop = (*stop, access.by_ferry(*stop[:2]))
        # An area's middle is usually trees, and a campground pin is often no better. Put the
        # place where you would park. A mapped viewpoint or tower keeps its exact position.
        if stop[2] <= poi_access.DRIVE_UP_MILES and (
                rings or ptype in ("camp_site", "caravan_site")):
            lat, lon = stop[:2]
            stop = (None, None, 0.0, *stop[3:])
        n_walk += stop[2] > poi_access.DRIVE_UP_MILES
        n_gated += stop[3]
        n_ferry += stop[4]
        cell = h3.str_to_int(h3.latlng_to_cell(lat, lon, RESOLUTION))
        if cell not in best or rank < best[cell][0]:
            best[cell] = (rank, lat, lon, name, code, stop)
    print(f"  {len(kept) - n_unreachable - n_walk:,} drive-up, {n_walk:,} a short walk, "
          f"{n_gated:,} of them behind a gate, {n_ferry:,} reached by car ferry; "
          f"{n_unreachable:,} dropped (no public road or lot in reach)")

    try:
        os.remove(small_path)   # the intermediate is disposable
    except OSError:
        pass

    _dark_note = ("(dark grids unavailable — no dark prefilter applied)"
                  if not _dark_lookup_ok else f"dropped {n_bright:,} too-bright")
    print(f"  Matched {n_seen:,} POI-typed objects; kept {n_named:,} dark+named "
          f"[{_dark_note}; dropped {n_water:,} in open water]; {len(best):,} unique H3 cells after dedup")
    if not best:
        print("  No POIs found — aborting (is this a valid .osm.pbf with the expected tags?)")
        sys.exit(1)

    cells, lats, lons, names, types, stops = [], [], [], [], [], []
    for cell, (_rank, lat, lon, name, type_code, stop) in best.items():
        cells.append(cell)
        lats.append(lat)
        lons.append(lon)
        names.append(name)
        types.append(type_code)
        stops.append(stop)

    os.makedirs(os.path.dirname(out_file) or ".", exist_ok=True)
    stats = encode_poi_npz(out_file, cells, lats, lons, names, types, stops)
    size_mb = os.path.getsize(out_file) / (1024 * 1024)

    # Per-type tally for a sanity check.
    type_counts = {}
    for _c, (_r, _la, _lo, _nm, tc, _st) in best.items():
        lbl = POI_TYPE_LABELS[tc]
        type_counts[lbl] = type_counts.get(lbl, 0) + 1
    print(f"\n  Saved → {out_file}  ({size_mb:.1f} MB)  "
          f"{stats['cells']:,} cells, {stats['unique_names']:,} unique names")
    print(f"  By type: {type_counts}")


def _report_known_stops(path: str) -> int:
    problems = check_known_stops(read_poi_npz(path))
    for line in problems:
        print(f"  KNOWN STOP CHANGED: {line}")
    return 1 if problems else 0


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pbf", type=Path, nargs="?", help="input Geofabrik .osm.pbf (one state)")
    ap.add_argument("--out", default=OUT_FILE, help="index file to write (default %(default)s)")
    ap.add_argument("--merge", nargs="+", metavar="NPZ",
                    help="combine per-state index files into --out")
    ap.add_argument("--prune-lakes", action="store_true",
                    help="only drop open-water POIs from the existing index")
    args = ap.parse_args(argv)
    if args.merge:
        print(f"Merged {merge_indexes(args.merge, args.out):,} POIs into {args.out}")
        return _report_known_stops(args.out)
    if args.prune_lakes:
        dropped = prune_open_water()
        print(f"Dropped {len(dropped)} open-water POIs from {OUT_FILE}")
        for name in sorted(dropped):
            print(f"  {name}")
        return 0
    if args.pbf is None:
        ap.error("a .osm.pbf is required unless --merge or --prune-lakes is given")
    if not args.pbf.exists():
        ap.error(f"input file not found: {args.pbf}")
    build_index(str(args.pbf), args.out)
    return _report_known_stops(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
