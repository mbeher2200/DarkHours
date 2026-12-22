"""
Work out where to park for each OpenStreetMap place. Used by osm_poi_builder.py.

For every place the answer is a real spot on the ground, a lot or a point on a road:
  - in an area (a campground, a park): its main lot, else its road;
  - drive-up: a public lot or a public road is within DRIVE_UP_MILES;
  - a short walk: a public lot within MAX_WALK_MILES along mapped roads and trails;
  - None: no legal way to get close by car, so the place is left out of the index.

A real parking lot is preferred to a few roadside spaces, and an open road to a gated one.
Places whose only parking is behind a gate are kept and marked, since the map rarely says when
a gate is shut. A gate into a neighborhood (NEIGHBORHOOD_STREETS) counts as private.
A car ferry joins an island's roads to the mainland; places reached only that way are marked.

Build time only. Needs numpy, scipy and osmium (requirements-build.txt).
"""

import array
import collections
import heapq
import math

import numpy as np

DRIVE_UP_MILES = 0.1
ON_THE_ROAD_MILES = 0.03    # a pull-off: you park at the place itself
# A place near a road but not on it is reached from a real lot, if one is this short a walk.
SHORT_WALK_MILES = 0.4
RV_PARK_MILES = 0.25    # an RV park is drive-up by nature; its own lanes are often unmapped
MAX_WALK_MILES = 1.25
# A lot this close counts even when no trail to it is mapped. The straight line is the walk.
NO_TRAIL_MILES = 0.25
# Roadside spaces and tiny lots lose to a real lot unless they save this much walking.
MINOR_LOT_PENALTY_MILES = 0.5
MINOR_LOT_M2 = 300                  # about ten spaces with their aisle
# A road joined to nothing this close to a public one is a gap in the map, not an island.
MAP_GAP_MILES = 0.05
# How far outside a campground or park its main lot may be.
AREA_LOT_MILES = 0.25
# How far a place or a lot may sit from the mapped network and still be joined to it.
SNAP_PLACE_MILES, SNAP_LOT_MILES = 0.15, 0.08
# A road network smaller than this is cut off from the rest: a ferry-only island or a gated
# base. In Georgia the largest are 266 (Robins AFB) and 127 (Sapelo Island).
MIN_NETWORK_WAYS = 300
# Behind a gate, this many differently named residential streets is a gated neighborhood, even
# when its gate is not tagged private. In Georgia no park behind a gate has more than two.
NEIGHBORHOOD_STREETS = 4
# A car ferry's end is docked at every road this close. Mapped docks are within 0.03 mi of a
# road, and the nearest one is often a lot aisle or a terminal lane cut off from the street.
FERRY_DOCK_MILES = 0.1

_CLOSED = frozenset({"private", "no", "customers", "permit", "residents", "employees",
                     "delivery", "military", "agricultural", "forestry", "emergency"})
# On a road, "customers" is a park or campground visitor, which is who we are sending.
_CLOSED_ROAD = _CLOSED - {"customers"}
_OPEN = frozenset({"yes", "designated", "permissive", "public", "official"})
# Fine for a jeep, not for the car someone is likely to arrive in.
_ROUGH = frozenset({"horrible", "very_horrible", "impassable"})
_FIRM_TRACK = frozenset({"grade1", "grade2"})
_BARE_GROUND = frozenset({"dirt", "earth", "ground", "grass", "mud", "sand"})
_BIG_ROADS = frozenset({"motorway", "motorway_link", "trunk", "trunk_link"})
_ROADS = _BIG_ROADS | {
    "primary", "primary_link", "secondary", "secondary_link", "tertiary", "tertiary_link",
    "unclassified", "residential", "living_street", "road", "service", "track"}
_GATES = frozenset({"gate", "lift_gate", "swing_gate", "sliding_gate", "chain"})
_ROADSIDE_PARKING = frozenset({"street_side", "lane", "on_kerb", "half_on_kerb", "shoulder", "layby"})
_VEHICLE_BLOCKS = frozenset({"bollard", "block", "log", "jersey_barrier", "debris"})
_PATHS = frozenset({"path", "footway", "steps", "pedestrian", "bridleway", "cycleway"})

_LAT_MILES = 69.05
_CELLS_PER_DEG = 50         # bucket size for "is this geometry near any place"


def _lon_miles(lat: float) -> float:
    return 69.17 * math.cos(math.radians(lat))


def closes_at_sunset(tags) -> bool:
    """True when the mapped opening hours end at sunset or dusk."""
    hours = (tags.get("opening_hours") or "").lower()
    return "-sunset" in hours or "-dusk" in hours or "-(sunset" in hours


def is_public_lot(tags) -> bool:
    return (tags.get("amenity") == "parking" and tags.get("access", "yes") not in _CLOSED
            and not closes_at_sunset(tags))


def lot_size(tags, outline=()) -> float:
    """Square metres. Roadside spaces count as 0, and a lot mapped as a point as the smallest
    real lot."""
    if tags.get("parking") in _ROADSIDE_PARKING:
        return 0.0
    if len(outline) < 4:
        return float(MINOR_LOT_M2)
    metres = np.array([_LAT_MILES, _lon_miles(outline[0][0])]) * 1609.34
    y, x = ((np.array(outline) - outline[0]) * metres).T
    return float(abs(np.dot(x[:-1], y[1:]) - np.dot(x[1:], y[:-1])) / 2)


def is_signed_open(tags) -> bool:
    """The road itself is tagged open to the public, which outranks a private gate on it."""
    return tags.get("motor_vehicle", tags.get("access")) in _OPEN


def is_drivable(tags) -> bool:
    """A way the public can drive in an ordinary car. Tracks count only when tagged open, or
    named as a road and not bare ground: that keeps forest roads and leaves out farm lanes and
    rail trails."""
    kind = tags.get("highway")
    if kind not in _ROADS:
        return False
    if tags.get("access") in _CLOSED_ROAD and tags.get("motor_vehicle") not in _OPEN:
        return False
    if tags.get("motor_vehicle") in _CLOSED_ROAD:
        return False
    smoothness = tags.get("smoothness")
    if tags.get("4wd_only") == "yes" or smoothness in _ROUGH or (
            smoothness == "very_bad" and tags.get("tracktype") not in _FIRM_TRACK):
        return False
    signed_open = tags.get("motor_vehicle") in _OPEN or tags.get("access") in _OPEN
    if kind == "service":
        return signed_open or tags.get("service") not in (
            "driveway", "drive-through", "emergency_access")
    if kind == "track":
        name = tags.get("name") or ""
        return (signed_open
                or (bool(name) and tags.get("access") != "customers"
                    and "trail" not in name.lower() and tags.get("surface") not in _BARE_GROUND))
    return True


def is_car_ferry(tags) -> bool:
    """A ferry route that carries cars. `motor_vehicle=no` wins over a stray `motorcar=yes`."""
    if tags.get("route") != "ferry" or tags.get("motor_vehicle") in _CLOSED_ROAD:
        return False
    return tags.get("motor_vehicle") in _OPEN or tags.get("motorcar") in _OPEN


def is_private_road(tags) -> bool:
    """A road the public may not use. A lot on one is not public, whatever its own tags say."""
    return (tags.get("highway") in _ROADS and tags.get("motor_vehicle") not in _OPEN
            and (tags.get("access") in _CLOSED_ROAD or tags.get("motor_vehicle") in _CLOSED_ROAD))


def is_walkable(tags) -> bool:
    kind = tags.get("highway")
    if kind in _BIG_ROADS or kind not in _ROADS | _PATHS:
        return False
    foot = tags.get("foot")
    return foot not in _CLOSED and (tags.get("access") not in _CLOSED or foot in _OPEN)


def barrier_kind(tags) -> "str | None":
    """What a node on a road does to public cars: "blocked" (bollard), "closed" (private gate),
    "gate" (may be shut at times), or None."""
    kind = tags.get("barrier")
    if kind in _VEHICLE_BLOCKS:
        return "blocked"
    if kind not in _GATES:
        return None
    vehicles = tags.get("motor_vehicle") or tags.get("access")
    return "closed" if vehicles in _CLOSED or tags.get("locked") == "yes" else "gate"


def lot_center(outline) -> "tuple[float, float]":
    """A point well inside a lot: of a grid over it, the one farthest from any edge.

    The average of the corners, or even the centroid, can fall outside an L-shaped or curved
    lot, in the trees beside it.
    """
    ring = np.asarray(outline, dtype=np.float64)
    if len(ring) < 4:
        return tuple(ring.mean(axis=0))
    (south, west), (north, east) = ring.min(axis=0), ring.max(axis=0)
    lats, lons = (np.linspace(lo, hi, 21) for lo, hi in ((south, north), (west, east)))
    edge = _Segments([np.vstack([ring, ring[:1]])])
    inside = [(edge.miles(a, b), a, b) for a in lats for b in lons if _inside(a, b, [ring])]
    if not inside:
        return tuple(ring.mean(axis=0))
    return tuple(float(v) for v in max(inside)[1:])


class _Segments:
    """Road polylines, for nearest-distance queries."""

    def __init__(self, lines):
        a = [w[:-1] for w in lines if len(w) > 1]
        b = [w[1:] for w in lines if len(w) > 1]
        self._a = np.concatenate(a) if a else np.empty((0, 2))
        self._b = np.concatenate(b) if b else np.empty((0, 2))
        order = np.argsort(self._a[:, 0], kind="stable")
        self._a, self._b = self._a[order], self._b[order]

    def miles(self, lat: float, lon: float) -> float:
        """Distance to the nearest road, or inf beyond ~2 miles."""
        return self.nearest(lat, lon)[0]

    def nearest(self, lat: float, lon: float) -> "tuple[float, float, float]":
        """(miles, lat, lon) of the closest point on any road; miles is inf beyond ~2 miles."""
        pad = 0.03
        i, j = np.searchsorted(self._a[:, 0], [lat - pad, lat + pad])
        near = np.abs(self._a[i:j, 1] - lon) < pad * 1.5
        a, b = self._a[i:j][near], self._b[i:j][near]
        if not len(a):
            return math.inf, lat, lon
        scale = np.array([_LAT_MILES, _lon_miles(lat)])
        p, d = (a - (lat, lon)) * scale, (b - a) * scale
        t = np.clip(-(p * d).sum(axis=1) / np.maximum((d * d).sum(axis=1), 1e-12), 0, 1)
        miles = np.hypot(*(p + t[:, None] * d).T)
        k = int(miles.argmin())
        spot = a[k] + t[k] * (b[k] - a[k])
        return float(miles[k]), float(spot[0]), float(spot[1])


def _inside(lat: float, lon: float, rings) -> bool:
    """Even-odd test against a list of (n, 2) lat/lon rings."""
    crossings = 0
    for ring in rings:
        y, x = np.asarray(ring, dtype=np.float64).T
        y2, x2 = np.roll(y, -1), np.roll(x, -1)
        spans = (y > lat) != (y2 > lat)
        cut = x[spans] + (lat - y[spans]) * (x2[spans] - x[spans]) / (y2[spans] - y[spans])
        crossings += int((lon < cut).sum())
    return crossings % 2 == 1


class AccessMap:
    """Public lots, drivable roads and walkable ways near a set of places."""

    def __init__(self, lots, roads, walks, gated_roads=(), sizes=None, closed_roads=(), aisles=(),
                 ferry_roads=()):
        """lots: (n, 2) lat/lon. The rest are lists of (n, 2) lat/lon polylines.
        `gated_roads` can only be reached through a gate. `sizes`: m² per lot, see
        lot_size. `closed_roads` are private, or cut off from the public network.
        `aisles` are the service roads among `roads` and `gated_roads`. `ferry_roads` are the
        ones among them that join the rest only by a car ferry."""
        self.lots = np.asarray(lots, dtype=np.float64).reshape(-1, 2)
        self.sizes = (np.full(len(self.lots), float(MINOR_LOT_M2)) if sizes is None
                      else np.asarray(sizes, dtype=np.float64))
        self.minor = self.sizes < MINOR_LOT_M2
        self._open, self._gated = _Segments(roads), _Segments(gated_roads)
        self._closed = _Segments(closed_roads)
        self._aisles = _Segments(aisles)
        self._ferry = _Segments(ferry_roads)
        if len(self.lots):
            self.lots = np.array([self._on_aisle(*p, m2) for p, m2 in zip(self.lots, self.sizes)])
        self._walks = [w for w in walks if len(w) > 1]
        self._boxes = np.array(
            [(*w.min(axis=0), *w.max(axis=0)) for w in self._walks]).reshape(-1, 4)

    def _on_aisle(self, lat: float, lon: float, m2: float) -> "tuple[float, float]":
        """Move a lot's pin onto the aisle or driveway through it, when one is mapped. Those are
        traced along the pavement; the outline of a lot often takes in trees."""
        miles, *spot = self._aisles.nearest(lat, lon)
        return tuple(spot) if miles * 1609.34 <= math.sqrt(m2) / 2 + 10 else (lat, lon)

    def behind_gate(self, lat: float, lon: float) -> bool:
        """True when the nearest road to this point is a gated one."""
        return self._gated.miles(lat, lon) < self._open.miles(lat, lon)

    def by_ferry(self, lat: float, lon: float) -> bool:
        """True when the nearest road to this point joins the rest only by a car ferry."""
        ferry = self._ferry.miles(lat, lon)
        return ferry < math.inf and ferry <= min(self._open.miles(lat, lon),
                                                 self._gated.miles(lat, lon))

    def lot_stop(self, lat: float, lon: float, outline=()) -> "tuple | None":
        """The answer for a place that is itself a parking lot. None if it is on a private or
        cut-off road."""
        if self._closed.miles(lat, lon) < min(self._open.miles(lat, lon), self._gated.miles(lat, lon)):
            return None
        spot = lot_center(outline) if len(outline) else (lat, lon)
        spot = self._on_aisle(*spot, lot_size({}, outline))
        return (*spot, 0.0, self.behind_gate(lat, lon))

    def _lots_near(self, lat: float, lon: float, miles: float):
        """(straight-line miles, lot row) within `miles`, nearest first."""
        if not len(self.lots):
            return []
        d = np.hypot((self.lots[:, 0] - lat) * _LAT_MILES,
                     (self.lots[:, 1] - lon) * _lon_miles(lat))
        rows = np.flatnonzero(d <= miles)
        return sorted((float(d[k]), int(k)) for k in rows)

    def _walk_to_lot(self, lat: float, lon: float, lots) -> "tuple[float, int] | None":
        """(miles, lot row) of the best lot along mapped ways: the shortest walk, with
        MINOR_LOT_PENALTY_MILES added for a minor lot."""
        if not len(self._boxes):
            return None
        scale = np.array([_LAT_MILES, _lon_miles(lat)])
        pad = (MAX_WALK_MILES + 0.3) / scale
        box = self._boxes
        hit = np.flatnonzero((box[:, 2] > lat - pad[0]) & (box[:, 0] < lat + pad[0])
                             & (box[:, 3] > lon - pad[1]) & (box[:, 1] < lon + pad[1]))
        graph = collections.defaultdict(list)
        for i in hit:
            way = self._walks[i]
            keys = [tuple(k) for k in np.rint(way * 1e7).astype(np.int64)]
            steps = np.hypot(*(np.diff(way, axis=0) * scale).T)
            for u, v, miles in zip(keys, keys[1:], steps):
                graph[u].append((v, miles))
                graph[v].append((u, miles))
        if not graph:
            return None
        nodes = list(graph)
        xy = np.array(nodes) / 1e7

        def snap(point):
            d = np.hypot(*((xy - point) * scale).T)
            k = int(d.argmin())
            return nodes[k], float(d[k])

        start, off = snap((lat, lon))
        if off > SNAP_PLACE_MILES:
            return None
        ends = collections.defaultdict(list)
        for _d, k in lots:
            node, gap = snap(self.lots[k])
            if gap <= SNAP_LOT_MILES:
                ends[node].append((gap, k))
        best = None                                     # (cost, miles, lot row)
        done: set = set()
        queue = [(off, start)]
        while queue:
            miles, u = heapq.heappop(queue)
            if u in done:
                continue
            if miles > MAX_WALK_MILES or (best and miles >= best[0]):
                break
            done.add(u)
            for gap, k in ends.get(u, ()):
                walk = miles + gap
                cost = walk + MINOR_LOT_PENALTY_MILES * bool(self.minor[k])
                if walk <= MAX_WALK_MILES and (best is None or cost < best[0]):
                    best = (cost, walk, k)
            for v, step in graph[u]:
                if v not in done:
                    heapq.heappush(queue, (miles + step, v))
        return best[1:] if best else None

    def _stop_in_area(self, lat: float, lon: float, rings, road_limit: float) -> "tuple | None":
        """The main lot of an area, else its road.

        The main lot is the largest one in the area. With none inside, it is the largest within
        AREA_LOT_MILES that connects to the area's road: a campground's day-use lot is often
        mapped just outside it.
        """
        rings = [np.asarray(r, dtype=np.float64) for r in rings]
        edge = _Segments(rings)
        scale = np.array([_LAT_MILES, _lon_miles(lat)])
        reach = max(np.hypot(*((r - (lat, lon)) * scale).T).max() for r in rings)
        near = [k for _d, k in self._lots_near(lat, lon, min(reach + AREA_LOT_MILES, 3.0))]
        inside = {k for k in near if _inside(*self.lots[k], rings)}
        beside = {k for k in near if k not in inside and edge.miles(*self.lots[k]) <= AREA_LOT_MILES}
        for behind in (False, True):
            miles, *spot = (self._gated if behind else self._open).nearest(lat, lon)
            has_road = miles < math.inf and (
                _inside(*spot, rings) or edge.miles(*spot) <= road_limit)

            def main_lot(rows, linked: bool) -> "int | None":
                rows = [k for k in rows if self.behind_gate(*self.lots[k]) is behind]
                for k in sorted(rows, key=lambda k: -self.sizes[k]):
                    if not linked or (has_road and self._walk_to_lot(*spot, [(0.0, k)])):
                        return k
                return None

            real = [k for k in inside if not self.minor[k]]
            k = main_lot(real, False)
            if k is None:
                k = main_lot([k for k in beside if not self.minor[k]], True)
            if k is not None:
                return (*self.lots[k], 0.0, behind)
            if has_road:
                return (*spot, 0.0, behind)
            k = main_lot(inside, False)
            if k is not None:
                return (*self.lots[k], 0.0, behind)
        return None

    def stop_for(self, lat: float, lon: float, rings=(),
                 road_limit: float = DRIVE_UP_MILES) -> "tuple | None":
        """(stop_lat, stop_lon, walk_miles, gated), or None when there is no way to get close.

        `rings` are the outer (lat, lon) rings of a place mapped as an area; (lat, lon) is then
        only its middle. `road_limit` is how close a road must be. Parking behind a gate is used
        only when there is none in the open.
        """
        if len(rings):
            stop = self._stop_in_area(lat, lon, rings, road_limit)
            if stop:
                return stop
        lots = self._lots_near(lat, lon, MAX_WALK_MILES)
        gated = {k for _d, k in lots if self.behind_gate(*self.lots[k])}
        for behind in (False, True):
            road_miles, *spot = (self._gated if behind else self._open).nearest(lat, lon)
            roadside = (*spot, road_miles, behind)
            usable = [x for x in lots if (x[1] in gated) is behind]
            beside = [x for x in usable if x[0] <= (
                ON_THE_ROAD_MILES if self.minor[x[1]] else DRIVE_UP_MILES)]
            if beside:
                return (*self.lots[beside[0][1]], beside[0][0], behind)
            if road_miles <= ON_THE_ROAD_MILES:
                return roadside
            walk = self._walk_to_lot(lat, lon, usable) if usable else None
            if walk is None and usable and usable[0][0] <= NO_TRAIL_MILES:
                walk = usable[0]
            if road_miles <= road_limit and not (
                    walk and walk[0] <= SHORT_WALK_MILES and not self.minor[walk[1]]):
                return roadside
            if walk:
                return (*self.lots[walk[1]], walk[0], behind)
        return None


def _network_labels(way_of_ref, refs, n_ways: int) -> "np.ndarray":
    """Per way, a number naming the road network it is part of."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    uniq, node = np.unique(refs, return_inverse=True)
    size = n_ways + uniq.size
    graph = coo_matrix((np.ones(refs.size, np.int8), (way_of_ref, n_ways + node)), (size, size))
    return connected_components(graph, directed=False)[1][:n_ways]


def _connected_ways(way_of_ref, refs, n_ways: int) -> "np.ndarray":
    """Bool per way: part of a road network with at least MIN_NETWORK_WAYS ways."""
    label = _network_labels(way_of_ref, refs, n_ways)
    return np.bincount(label)[label] >= MIN_NETWORK_WAYS


def _gated_neighborhoods(label, behind, streets) -> "np.ndarray":
    """Bool per way: behind a gate, in a pocket of road (one `label`) with NEIGHBORHOOD_STREETS
    or more differently named residential streets. `streets`: the name of each residential way,
    else None."""
    label, behind = np.asarray(label), np.asarray(behind, dtype=bool)
    named = {(int(n), s) for n, s, b in zip(label, streets, behind) if b and s}
    count = collections.Counter(n for n, _s in named)
    return behind & np.isin(label, [n for n, k in count.items() if k >= NEIGHBORHOOD_STREETS])


def _split(refs, line, barriers) -> list:
    """Cut a way at its barriers: [(node refs, polyline, barrier refs at its ends)]. A barrier
    is in neither side's node refs, so the two sides are no longer connected."""
    parts, ids, shape, ends = [], [], [], []
    for ref, point in zip(refs, line):
        shape.append(point)
        if ref in barriers:
            parts.append((ids, shape, [*ends, ref]))
            ids, shape, ends = [], [point], [ref]
        else:
            ids.append(ref)
    parts.append((ids, shape, ends))
    return [p for p in parts if p[0]]


def _car_ferries(pbf_path: str) -> list:
    """Each car ferry route in the file: (node refs, [(ref, lat, lon) of its two ends])."""
    import osmium
    routes = [[n.ref for n in o.nodes] for o in osmium.FileProcessor(pbf_path, osmium.osm.WAY)
              .with_filter(osmium.filter.KeyFilter("route")) if is_car_ferry(o.tags)]
    ends = {r for refs in routes for r in (refs[0], refs[-1])}
    if not ends:
        return []
    where = {o.id: (o.lat, o.lon) for o in osmium.FileProcessor(pbf_path, osmium.osm.NODE)
             .with_filter(osmium.filter.IdFilter(ends))}
    return [(refs, [(r, *where[r]) for r in {refs[0], refs[-1]} if r in where]) for refs in routes]


def _dock(ferries, dock_nodes) -> list:
    """The node refs of each car ferry, plus every road node within FERRY_DOCK_MILES of its
    ends. `dock_nodes`: (ref, lat, lon) of road nodes near ferry ends."""
    if not dock_nodes:
        return [refs for refs, _ends in ferries]
    ref, lat, lon = (np.array(c) for c in zip(*dock_nodes))
    docked = []
    for refs, ends in ferries:
        near = set()
        for _r, la, lo in ends:
            miles = np.hypot((lat - la) * _LAT_MILES, (lon - lo) * _lon_miles(la))
            near.update(ref[miles <= FERRY_DOCK_MILES].tolist())
        docked.append(refs + sorted(near))
    return docked


def load_access_map(pbf_path: str, places) -> AccessMap:
    """Read lots, roads, gates and trails near `places` ((lat, lon) pairs) from a .osm.pbf."""
    import osmium

    def bucket(lat, lon):
        return math.floor(lat * _CELLS_PER_DEG), math.floor(lon * _CELLS_PER_DEG)

    near = {(i + di, j + dj) for i, j in {bucket(*p) for p in places}
            for di in (-1, 0, 1) for dj in (-1, 0, 1)}
    lots, sizes, walks, private = [], [], [], []
    roads, road_ids, is_aisle, streets = [], [], [], []
    pending, openable = [], set()       # ways that meet a barrier; gates on a road signed open
    barriers: dict = {}                             # node ref → barrier_kind
    refs, owner = array.array("q"), array.array("q")
    gate_refs, gate_owner = [], []                  # links that exist only when gates are open
    shut_refs, shut_owner = [], []                  # links through a barrier that never opens
    ferries = _car_ferries(pbf_path)
    docks = {(i + di, j + dj) for _refs, ends in ferries for _r, *p in ends
             for i, j in [bucket(*p)] for di in (-1, 0, 1) for dj in (-1, 0, 1)}
    dock_nodes = []                                 # road nodes near a car ferry's end
    n_parts = 0

    def add_road(part_ids, shape, ends, close, aisle, street):
        nonlocal n_parts
        streets.append(street)
        for ref in ends:
            is_gate = barriers[ref] == "gate"
            (gate_refs if is_gate else shut_refs).append(ref)
            (gate_owner if is_gate else shut_owner).append(n_parts)
        refs.extend(part_ids)
        owner.extend([n_parts] * len(part_ids))
        if close:
            roads.append(np.array(shape))
            road_ids.append(n_parts)
            is_aisle.append(aisle)
        n_parts += 1

    # Nodes come before ways in a .pbf, so every barrier is known before its road.
    for obj in (osmium.FileProcessor(pbf_path).with_locations()
                .with_filter(osmium.filter.KeyFilter("amenity", "highway", "barrier"))):
        tags = obj.tags
        if obj.is_node():
            kind = barrier_kind(tags)
            if kind:
                barriers[obj.id] = kind
            if is_public_lot(tags) and bucket(obj.lat, obj.lon) in near:
                lots.append((obj.lat, obj.lon))
                sizes.append(lot_size(tags))
            continue
        if not obj.is_way():
            continue
        drivable, walkable, lot = is_drivable(tags), is_walkable(tags), is_public_lot(tags)
        no_entry = is_private_road(tags)
        if not (drivable or walkable or lot or no_entry):
            continue
        nodes = [(n.ref, (n.lat, n.lon)) for n in obj.nodes if n.location.valid()]
        if not nodes:
            continue
        line = [p for _ref, p in nodes]
        if lot:
            if bucket(*line[0]) in near:
                lots.append(lot_center(line))
                sizes.append(lot_size(tags, line))
            continue
        close = any(bucket(*p) in near for p in line)
        if walkable and close:
            walks.append(np.array(line))
        if no_entry and close:
            private.append(np.array(line))
        if drivable:                    # every road counts toward connectivity
            ids = [r for r, _p in nodes]
            if docks:
                dock_nodes.extend((r, *p) for r, p in nodes if bucket(*p) in docks)
            aisle = tags.get("highway") == "service"
            street = tags.get("name") if tags.get("highway") == "residential" else None
            met = [r for r in ids if r in barriers]
            if not met:
                add_road(ids, line, (), close, aisle, street)
                continue
            pending.append((ids, line, close, aisle, street))
            if is_signed_open(tags):
                openable.update(r for r in met if barriers[r] == "closed")
    barriers.update(dict.fromkeys(openable, "gate"))
    for ids, line, close, aisle, street in pending:
        for part_ids, shape, ends in _split(ids, line, barriers):
            add_road(part_ids, shape, ends, close, aisle, street)
    if not roads:
        return AccessMap([], [], walks)

    refs, owner = np.array(refs, dtype=np.int64), np.array(owner, dtype=np.int64)
    ferry_refs, ferry_owner = [], []    # a ferry is a link like a road, never a place to stop
    for ids in _dock(ferries, dock_nodes):
        ferry_refs.extend(ids)
        ferry_owner.extend([n_parts] * len(ids))
        streets.append(None)
        n_parts += 1

    def links(more_owner, more_refs):
        return (np.append(owner, np.array(more_owner, dtype=np.int64)),
                np.append(refs, np.array(more_refs, dtype=np.int64)), n_parts)

    def network(more_owner, more_refs):
        return _connected_ways(*links(more_owner, more_refs))

    label = _network_labels(*links(ferry_owner, ferry_refs))
    in_open = np.bincount(label)[label] >= MIN_NETWORK_WAYS
    in_reach = network(gate_owner + ferry_owner, gate_refs + ferry_refs)
    in_reach &= ~_gated_neighborhoods(label, in_reach & ~in_open, streets)
    by_land = network(gate_owner, gate_refs)
    in_all = network(gate_owner + shut_owner + ferry_owner, gate_refs + shut_refs + ferry_refs)
    split = [(w, in_open[i], in_reach[i]) for w, i in zip(roads, road_ids)]
    opened = [w for w, o, _r in split if o]
    gated = [w for w, o, r in split if r and not o]
    # Behind a barrier that never opens, versus joined to nothing: an island, or a gap in the map.
    closed = private + [w for w, i in zip(roads, road_ids) if in_all[i] and not in_reach[i]]
    loose = _Segments([w for w, i in zip(roads, road_ids) if not in_all[i]])
    linked, shut = _Segments(opened + gated), _Segments(closed)

    def is_served(lat, lon) -> bool:
        reach = linked.miles(lat, lon)
        return reach <= shut.miles(lat, lon) and (
            reach <= MAP_GAP_MILES or reach <= loose.miles(lat, lon))

    served = [is_served(*p) for p in lots]
    return AccessMap([p for p, ok in zip(lots, served) if ok], opened, walks, gated,
                     [m for m, ok in zip(sizes, served) if ok], closed,
                     [w for w, i, a in zip(roads, road_ids, is_aisle) if a and in_reach[i]],
                     [w for w, i in zip(roads, road_ids) if in_reach[i] and not by_land[i]])
