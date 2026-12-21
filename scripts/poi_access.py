"""
Work out where to park for each OpenStreetMap place. Used by osm_poi_builder.py.

For every place the answer is one of:
  - drive-up: a public lot or a public road is within DRIVE_UP_MILES;
  - a short walk: a public lot within MAX_WALK_MILES along mapped roads and trails;
  - None: no legal way to get close by car, so the place is left out of the index.

Build time only. Needs numpy, scipy and osmium (requirements-build.txt).
"""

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
_PATHS = frozenset({"path", "footway", "steps", "pedestrian", "bridleway", "cycleway"})

_LAT_MILES = 69.05
_CELLS_PER_DEG = 50         # bucket size for "is this geometry near any place"


def _lon_miles(lat: float) -> float:
    return 69.17 * math.cos(math.radians(lat))


def is_public_lot(tags) -> bool:
    return tags.get("amenity") == "parking" and tags.get("access", "yes") not in _CLOSED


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


def lot_stop(lat: float, lon: float) -> tuple:
    """The answer for a place that is itself a parking lot."""
    return lat, lon, 0.0


class AccessMap:
    """Public lots, drivable roads and walkable ways near a set of places."""

    def __init__(self, lots, roads, walks):
        """lots: (n, 2) lat/lon. roads, walks: lists of (n, 2) lat/lon polylines."""
        self.lots = np.asarray(lots, dtype=np.float64).reshape(-1, 2)
        a = [w[:-1] for w in roads if len(w) > 1]
        b = [w[1:] for w in roads if len(w) > 1]
        self._a = np.concatenate(a) if a else np.empty((0, 2))
        self._b = np.concatenate(b) if b else np.empty((0, 2))
        order = np.argsort(self._a[:, 0], kind="stable")
        self._a, self._b = self._a[order], self._b[order]
        self._walks = [w for w in walks if len(w) > 1]
        self._boxes = np.array(
            [(*w.min(axis=0), *w.max(axis=0)) for w in self._walks]).reshape(-1, 4)

    def road_miles(self, lat: float, lon: float) -> float:
        """Distance to the nearest drivable road, or inf beyond ~2 miles."""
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

    def stop_for(self, lat: float, lon: float, outline=(),
                 road_limit: float = DRIVE_UP_MILES) -> "tuple | None":
        """(stop_lat, stop_lon, walk_miles), or None when there is no way to get close.

        stop_lat and stop_lon are None for a drive-up place with no mapped lot: route to the
        place itself. `outline` is extra (lat, lon) points on the edge of an area, so a large
        campground beside a road counts as drive-up. `road_limit` is how close a road must be.
        """
        lots = self._lots_near(lat, lon, MAX_WALK_MILES)
        if lots and lots[0][0] <= DRIVE_UP_MILES:
            return (*self.lots[lots[0][1]], lots[0][0])
        if min(self.road_miles(*p) for p in ((lat, lon), *outline)) <= road_limit:
            return None, None, 0.0
        if not lots:
            return None
        walk = self._walk_to_lot(lat, lon, lots)
        if walk is None and lots[0][0] <= NO_TRAIL_MILES:
            walk = lots[0]
        return (*self.lots[walk[1]], walk[0]) if walk else None


def _connected_ways(way_of_ref, refs, n_ways: int) -> "np.ndarray":
    """Bool per way: part of a road network with at least MIN_NETWORK_WAYS ways."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    uniq, node = np.unique(refs, return_inverse=True)
    size = n_ways + uniq.size
    graph = coo_matrix((np.ones(refs.size, np.int8), (way_of_ref, n_ways + node)), (size, size))
    label = connected_components(graph, directed=False)[1][:n_ways]
    return np.bincount(label)[label] >= MIN_NETWORK_WAYS


def load_access_map(pbf_path: str, places) -> AccessMap:
    """Read lots, roads and trails near `places` ((lat, lon) pairs) from a .osm.pbf."""
    import osmium

    def bucket(lat, lon):
        return math.floor(lat * _CELLS_PER_DEG), math.floor(lon * _CELLS_PER_DEG)

    near = {(i + di, j + dj) for i, j in {bucket(*p) for p in places}
            for di in (-1, 0, 1) for dj in (-1, 0, 1)}
    lots, roads, road_ids, walks = [], [], [], []
    refs, counts = [], []
    ways = (osmium.FileProcessor(pbf_path).with_locations()
            .with_filter(osmium.filter.KeyFilter("amenity", "highway")))
    for obj in ways:
        tags = obj.tags
        if obj.is_node():
            if is_public_lot(tags) and bucket(obj.lat, obj.lon) in near:
                lots.append((obj.lat, obj.lon))
            continue
        if not obj.is_way():
            continue
        drivable, walkable, lot = is_drivable(tags), is_walkable(tags), is_public_lot(tags)
        if not (drivable or walkable or lot):
            continue
        line = [(n.lat, n.lon) for n in obj.nodes if n.location.valid()]
        if not line:
            continue
        if lot:
            lat, lon = (sum(c) / len(line) for c in zip(*line))
            if bucket(lat, lon) in near:
                lots.append((lat, lon))
            continue
        if drivable:                    # every road counts toward connectivity
            ids = [n.ref for n in obj.nodes]
            refs.extend(ids)
            counts.append(len(ids))
        if any(bucket(*p) in near for p in line):
            shape = np.array(line)
            if walkable:
                walks.append(shape)
            if drivable:
                roads.append(shape)
                road_ids.append(len(counts) - 1)
    if roads:
        linked = _connected_ways(np.repeat(np.arange(len(counts)), counts),
                                 np.array(refs, dtype=np.int64), len(counts))
        cut_off = AccessMap([], [w for w, i in zip(roads, road_ids) if not linked[i]], [])
        roads = [w for w, i in zip(roads, road_ids) if linked[i]]
        reachable = AccessMap([], roads, [])
        lots = [p for p in lots if cut_off.road_miles(*p) > SNAP_LOT_MILES
                or reachable.road_miles(*p) <= SNAP_LOT_MILES]
    return AccessMap(lots, roads, walks)
