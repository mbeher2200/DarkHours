"""
Work out where to park for each OpenStreetMap place. Used by osm_poi_builder.py.

For every place the answer is one of:
  - drive-up: a public lot or a public road is within DRIVE_UP_MILES;
  - a short walk: a public lot within MAX_WALK_MILES along mapped roads and trails;
  - None: no legal way to get close by car, so the place is left out of the index.

Parking behind a gate counts only for campgrounds. Elsewhere a gate usually means the road is
closed at night, which is when people would go.

Build time only. Needs numpy, scipy and osmium (requirements-build.txt).
"""

import array
import collections
import heapq
import math

import numpy as np

DRIVE_UP_MILES = 0.1
RV_PARK_MILES = 0.25    # an RV park is drive-up by nature; its own lanes are often unmapped
MAX_WALK_MILES = 1.0
# A lot this close counts even when no trail to it is mapped. The straight line is the walk.
NO_TRAIL_MILES = 0.25
# How far a place or a lot may sit from the mapped network and still be joined to it.
SNAP_PLACE_MILES, SNAP_LOT_MILES = 0.15, 0.08
# A road network smaller than this is cut off from the rest: a ferry-only island or a gated
# base. In Georgia the largest are 266 (Robins AFB) and 127 (Sapelo Island).
MIN_NETWORK_WAYS = 300

_CLOSED = frozenset({"private", "no", "customers", "permit", "residents", "employees",
                     "delivery", "military", "agricultural", "forestry", "emergency"})
_OPEN = frozenset({"yes", "designated", "permissive", "public", "official"})
_BIG_ROADS = frozenset({"motorway", "motorway_link", "trunk", "trunk_link"})
_ROADS = _BIG_ROADS | {
    "primary", "primary_link", "secondary", "secondary_link", "tertiary", "tertiary_link",
    "unclassified", "residential", "living_street", "road", "service", "track"}
_GATES = frozenset({"gate", "lift_gate", "swing_gate", "sliding_gate", "chain"})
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


def is_drivable(tags) -> bool:
    """A way the public can drive. Tracks count only when named as a road or tagged open:
    that keeps forest roads and leaves out farm lanes and rail trails."""
    kind = tags.get("highway")
    if kind not in _ROADS:
        return False
    if tags.get("access") in _CLOSED and tags.get("motor_vehicle") not in _OPEN:
        return False
    if tags.get("motor_vehicle") in _CLOSED:
        return False
    if kind == "service":
        return tags.get("service") not in ("driveway", "drive-through", "emergency_access")
    if kind == "track":
        name = tags.get("name") or ""
        return (tags.get("motor_vehicle") in _OPEN or tags.get("access") in _OPEN
                or (bool(name) and "trail" not in name.lower()))
    return True


def is_walkable(tags) -> bool:
    kind = tags.get("highway")
    if kind in _BIG_ROADS or kind not in _ROADS | _PATHS:
        return False
    foot = tags.get("foot")
    return foot not in _CLOSED and (tags.get("access") not in _CLOSED or foot in _OPEN)


def barrier_kind(tags) -> "str | None":
    """"closed" when a node on a road stops the public, "gate" when it might, else None."""
    kind = tags.get("barrier")
    if kind in _VEHICLE_BLOCKS:
        return "closed"
    if kind not in _GATES:
        return None
    vehicles = tags.get("motor_vehicle") or tags.get("access")
    return "closed" if vehicles in _CLOSED or tags.get("locked") == "yes" else "gate"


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
        pad = 0.03
        i, j = np.searchsorted(self._a[:, 0], [lat - pad, lat + pad])
        near = np.abs(self._a[i:j, 1] - lon) < pad * 1.5
        a, b = self._a[i:j][near], self._b[i:j][near]
        if not len(a):
            return math.inf
        scale = np.array([_LAT_MILES, _lon_miles(lat)])
        p, d = (a - (lat, lon)) * scale, (b - a) * scale
        t = np.clip(-(p * d).sum(axis=1) / np.maximum((d * d).sum(axis=1), 1e-12), 0, 1)
        return float(np.hypot(*(p + t[:, None] * d).T).min())


class AccessMap:
    """Public lots, drivable roads and walkable ways near a set of places."""

    def __init__(self, lots, roads, walks, gated_roads=()):
        """lots: (n, 2) lat/lon. The rest are lists of (n, 2) lat/lon polylines.
        `gated_roads` can only be reached through a gate."""
        self.lots = np.asarray(lots, dtype=np.float64).reshape(-1, 2)
        self._open, self._gated = _Segments(roads), _Segments(gated_roads)
        self._walks = [w for w in walks if len(w) > 1]
        self._boxes = np.array(
            [(*w.min(axis=0), *w.max(axis=0)) for w in self._walks]).reshape(-1, 4)

    def behind_gate(self, lat: float, lon: float) -> bool:
        """True when the nearest road to this point is a gated one."""
        return self._gated.miles(lat, lon) < self._open.miles(lat, lon)

    def lot_stop(self, lat: float, lon: float) -> "tuple | None":
        """The answer for a place that is itself a parking lot."""
        return None if self.behind_gate(lat, lon) else (lat, lon, 0.0, False)

    def _lots_near(self, lat: float, lon: float, miles: float):
        """(straight-line miles, lot row) within `miles`, nearest first."""
        if not len(self.lots):
            return []
        d = np.hypot((self.lots[:, 0] - lat) * _LAT_MILES,
                     (self.lots[:, 1] - lon) * _lon_miles(lat))
        rows = np.flatnonzero(d <= miles)
        return sorted((float(d[k]), int(k)) for k in rows)

    def _walk_to_lot(self, lat: float, lon: float, lots) -> "tuple[float, int] | None":
        """(miles, lot row) of the lot with the shortest walk along mapped ways."""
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
        best = None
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
                if best is None or miles + gap < best[0]:
                    best = (miles + gap, k)
            for v, step in graph[u]:
                if v not in done:
                    heapq.heappush(queue, (miles + step, v))
        return best if best and best[0] <= MAX_WALK_MILES else None

    def stop_for(self, lat: float, lon: float, outline=(), road_limit: float = DRIVE_UP_MILES,
                 gates_ok: bool = False) -> "tuple | None":
        """(stop_lat, stop_lon, walk_miles, gated), or None when there is no way to get close.

        stop_lat and stop_lon are None for a drive-up place with no mapped lot: route to the
        place itself. `outline` is extra (lat, lon) points on the edge of an area, so a large
        campground beside a road counts as drive-up. `road_limit` is how close a road must be.
        `gates_ok` also accepts parking behind a gate, when there is none in the open.
        """
        points = ((lat, lon), *outline)
        lots = self._lots_near(lat, lon, MAX_WALK_MILES)
        gated = {k for _d, k in lots if self.behind_gate(*self.lots[k])}
        for behind in (False, True) if gates_ok else (False,):
            usable = [x for x in lots if (x[1] in gated) is behind]
            road = self._gated if behind else self._open
            if usable and usable[0][0] <= DRIVE_UP_MILES:
                return (*self.lots[usable[0][1]], usable[0][0], behind)
            if min(road.miles(*p) for p in points) <= road_limit:
                return None, None, 0.0, behind
            if not usable:
                continue
            walk = self._walk_to_lot(lat, lon, usable)
            if walk is None and usable[0][0] <= NO_TRAIL_MILES:
                walk = usable[0]
            if walk:
                return (*self.lots[walk[1]], walk[0], behind)
        return None


def _connected_ways(way_of_ref, refs, n_ways: int) -> "np.ndarray":
    """Bool per way: part of a road network with at least MIN_NETWORK_WAYS ways."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    uniq, node = np.unique(refs, return_inverse=True)
    size = n_ways + uniq.size
    graph = coo_matrix((np.ones(refs.size, np.int8), (way_of_ref, n_ways + node)), (size, size))
    label = connected_components(graph, directed=False)[1][:n_ways]
    return np.bincount(label)[label] >= MIN_NETWORK_WAYS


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


def load_access_map(pbf_path: str, places) -> AccessMap:
    """Read lots, roads, gates and trails near `places` ((lat, lon) pairs) from a .osm.pbf."""
    import osmium

    def bucket(lat, lon):
        return math.floor(lat * _CELLS_PER_DEG), math.floor(lon * _CELLS_PER_DEG)

    near = {(i + di, j + dj) for i, j in {bucket(*p) for p in places}
            for di in (-1, 0, 1) for dj in (-1, 0, 1)}
    lots, walks = [], []
    roads, road_ids = [], []
    barriers: dict = {}                             # node ref → "gate" | "closed"
    refs, owner = array.array("q"), array.array("q")
    gate_refs, gate_owner = [], []                  # links that exist only when gates are open
    n_parts = 0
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
            continue
        if not obj.is_way():
            continue
        drivable, walkable, lot = is_drivable(tags), is_walkable(tags), is_public_lot(tags)
        if not (drivable or walkable or lot):
            continue
        nodes = [(n.ref, (n.lat, n.lon)) for n in obj.nodes if n.location.valid()]
        if not nodes:
            continue
        line = [p for _ref, p in nodes]
        if lot:
            lat, lon = (sum(c) / len(line) for c in zip(*line))
            if bucket(lat, lon) in near:
                lots.append((lat, lon))
            continue
        close = any(bucket(*p) in near for p in line)
        if walkable and close:
            walks.append(np.array(line))
        if drivable:                    # every road counts toward connectivity
            for ids, shape, ends in _split([r for r, _p in nodes], line, barriers):
                through = [r for r in ends if barriers[r] == "gate"]
                gate_refs.extend(through)
                gate_owner.extend([n_parts] * len(through))
                refs.extend(ids)
                owner.extend([n_parts] * len(ids))
                if close:
                    roads.append(np.array(shape))
                    road_ids.append(n_parts)
                n_parts += 1
    if not roads:
        return AccessMap(lots, [], walks)

    refs, owner = np.array(refs, dtype=np.int64), np.array(owner, dtype=np.int64)
    in_open = _connected_ways(owner, refs, n_parts)
    in_reach = _connected_ways(np.append(owner, np.array(gate_owner, dtype=np.int64)),
                               np.append(refs, np.array(gate_refs, dtype=np.int64)), n_parts)
    split = [(w, in_open[i], in_reach[i]) for w, i in zip(roads, road_ids)]
    opened = [w for w, o, _r in split if o]
    gated = [w for w, o, r in split if r and not o]
    cut_off = _Segments([w for w, _o, r in split if not r])
    linked = _Segments(opened + gated)
    lots = [p for p in lots if linked.miles(*p) <= cut_off.miles(*p)]
    return AccessMap(lots, opened, walks, gated)
