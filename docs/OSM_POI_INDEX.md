# Routable OSM POI Index

A pre-built H3 index of named, routable OpenStreetMap POIs used by `find_nearby` to
surface **reachable** dark sky. When a POI (parking lot, viewpoint, campsite, rest area)
sits on a dark pixel, the search returns *the POI* — which is reachable, already named,
and carries a real coordinate to route — instead of a raw, often-unreachable wilderness
pixel.

- **Source of truth:** OpenStreetMap (Geofabrik per-state `.osm.pbf` extracts).
- **Artifact:** `cache/osm_pois.npz` — **committed** (a `.gitignore` exception; staged
  into the worker and API Lambda zips). ~0.7 MB, ~31k POIs.
- **Builder:** `scripts/osm_poi_builder.py` (offline; needs `requirements-build.txt`).
- **Parking:** `scripts/poi_access.py` (build time) finds where to park for each POI.
- **Refresh:** `scripts/update_pois.sh` (per state: download → build → delete; then merge).
- **Runtime:** `darksky._load_poi_h3_index` / `_extract_poi_candidates`.

## License / attribution (ODbL — required)

The source is © OpenStreetMap contributors, licensed under the **ODbL**. `cache/osm_pois.npz`
is a *derivative database* and is redistributed under ODbL. Keep the attribution
**“© OpenStreetMap contributors”** visible wherever the data is used — it is in the web app
colophon (`apps/web/src/App.tsx`). Do not remove it.

## Why it exists

The darkest pixels are often unreachable backcountry, which both answers the wrong question
("where is it dark" vs. "where can I drive to") and makes the AWS route matrix snap a
wilderness coordinate to a far-off road. A POI is, by construction, an established place
with a road, a name, and a coordinate. So when a POI falls inside a dark area:
- **Surface the POI** (`is_poi=True`) — reachable + pre-named (no reverse-geocode).
- **Route only POIs** — raw fallbacks are never sent to the route matrix.
- **US origins get POIs only**, in this order:

  | Step | Offered |
  |---|---|
  | 1 | Spots at the normal threshold (Bortle ≤ 3, and darker than the origin) |
  | 2 | If none are usable and the origin is Bortle 5+: Bortle ≤ 4 spots |
  | 3 | Sights at the normal threshold |
  | 4 | Nothing. `best_available` is null and the UI suggests a wider radius |

  Spots are the types in `_SPOT_TYPES`: parking, viewpoint, camp_site, rest_area, caravan_site,
  picnic_site, observatory, pier, lighthouse, tower. Every other type is a sight.

  A POI on a PAD-US blacklisted cell is not usable. The origin counts as US when its
  reverse-geocoded name ends in a state code (`_is_us_settlement`).
- **Raw pixels** (`is_poi=False`) are the fallback for origins outside the US, or when the
  index file is missing. The frontend marks these "Remote" and links the raw coordinate to a map.

## POI types

Extracted from nodes **and** areas (a name tag is required — an established, displayable
destination). `poi_type` is the index into `_POI_TYPE_LABELS` (18 types), drawn from the
`amenity / tourism / highway / man_made / leisure / historic` keys, e.g. `tourism=viewpoint`/
`camp_site`/`caravan_site`/`picnic_site`/`information`/`attraction`, `man_made=observatory`/
`lighthouse`/`pier`/`tower` (the last **only** for `tower:type=observation` — broadcast masts
are excluded), `amenity=parking`/`ranger_station`, `highway=rest_area`,
`leisure=summer_camp`/`firepit`/`beach_resort`, and `historic=*` (folded into one `historic`
type; `historic=tower` → `tower`). Urban-recreation tags (playground, pitch, sports_centre,
…) are intentionally **not** indexed — they're never dark-sky destinations.
`POI_TYPE_LABELS` is **append-only** — existing codes are a stored contract in the committed
`.npz`; add new types only at the end. See `scripts/osm_poi_builder.POI_TYPE_LABELS` /
`darksky._POI_TYPE_LABELS` / `apps/web/src/types.ts PoiType` for the canonical list (kept in
sync). One POI per H3 res-7 cell; on collision the better astro destination wins
(`_POI_PRIORITY`: every spot type ranks above every sight).

## Build-time filters (keep the index lean despite a broad tag set)

The query-time dark-mask drops bright POIs, but storing them still bloats the committed file.
So the builder filters up front:
- **`_is_usable_name`** — rejects junk names (fewer than 3 letters, mile markers, `unknown`/`unnamed`,
  and `closed` — kills the OSM `"9"`, `"Mile 1.3"` and `"… (Closed)"` cases).
- **`_is_open`** — drops `access=no/private`, scout, group-only, `disused`/`abandoned` POIs and
  ones whose opening hours end at sunset or dusk (lifecycle-prefixed
  tags like `disused:amenity=…` never match the exact-key `KeyFilter` in the first place).
- **Dark prefilter (`DARK_KEEP_BORTLE = 4`)** — `find_nearby`'s dark threshold is always
  Bortle ≤3, so a POI in a brighter area can *never* be a result. The builder samples the
  engine's own `darksky.lookup` and drops anything above Bortle 4 (+1 margin). This needs the
  **local light-pollution grids**; if they're absent the prefilter is skipped (and logged) so
  the build still works (just larger). Because of this, broad/urban tags (playground, pitch,
  …) cost almost nothing — their bright instances are dropped at build time.
- **Open-water filter (`_in_open_water`)** drops a POI on a lake with no land within
  1 km (reef lights, shipwrecks), using `cache/lake_mask.npz`. `_ISLAND_POIS` lists the
  exceptions. `python scripts/osm_poi_builder.py --prune-lakes` applies it to the existing
  index without a `.pbf`. See [LAKE_MASK.md](LAKE_MASK.md).

## Parking and access (`scripts/poi_access.py`)

Each POI gets one of these at build time:

Checked in this order. "Road" means the nearest point on it.

| Place | Rule | Stop |
|---|---|---|
| Mapped as an area | Real lot in the area | Largest lot |
| Mapped as an area | Real lot within 0.25 mi of its edge, connected to its road | Largest lot |
| Mapped as an area | Public road in the area or within 0.1 mi of its edge (RV parks 0.25) | Road |
| Any | Real lot within 0.1 mi, or roadside spaces within 0.03 mi | Lot |
| Any | Public road within 0.03 mi | Road |
| Any | Public road within 0.1 mi, but a real lot within 0.4 mi by trail | Lot |
| Any | Public road within 0.1 mi | Road |
| Any | Public lot within 1.25 mi along mapped roads and trails | Lot |
| Any | No mapped trail, but a lot within 0.25 mi in a straight line | Lot |
| Any | None of the above | Not in the index |

Areas and campgrounds you can drive to are stored at their stop. Other places keep their mapped
position, with the stop and the walk stored beside it.

Choosing between lots: open before gated, then the shortest walk. Roadside spaces
(`parking=street_side`, `lane`, …) and lots under 300 m² count as 0.5 mi farther than they are.
A place whose only parking is behind a gate is stored as gated, and results show "Gated road".

- Public lot: `amenity=parking`, named or not, without a restrictive `access` tag or hours
  that end at sunset.
- Public road: excludes private roads, driveways not tagged open, `4wd_only=yes`, `smoothness` of
  `horrible` or worse, and `very_bad` unless `tracktype` is `grade1` or `grade2`. `access=customers`
  counts as open. A `highway=track` counts when it is tagged open to vehicles, or named (not a "trail")
  and not bare ground.
- A lot whose nearest road is private or cut off is not public, including lots in the index as
  places themselves.
- A lot's pin is on the service road or aisle through it, else the point inside it farthest from
  its edges (`lot_center`).
- `scripts/poi_known_stops.json` holds stops people have confirmed. The builder reports any that
  moved and exits 1.
- Gate: a `barrier` node on the road (`gate`, `lift_gate`, `swing_gate`, `sliding_gate`,
  `chain`). A gate tagged private or locked closes the road, unless the road itself is
  tagged open. A bollard or block always does.
- Gated neighborhood: roads behind a gate with 4 or more differently named `highway=residential`
  streets (`NEIGHBORHOOD_STREETS`) count as private, whatever the gate's tags.
- Roads and lots on a network of fewer than 300 connected ways do not count (boat-only islands, gated bases).
- Car ferry: a `route=ferry` way tagged `motor_vehicle=yes` or `motorcar=yes` (and not
  `motor_vehicle=no`) links the roads at its ends. Each end links to every road node within
  0.1 mi (`FERRY_DOCK_MILES`). A ferry is never a stop. Stops whose roads join the rest only
  by a car ferry get `ferry`.
- The access test runs before the one-POI-per-cell dedup.

`_aws_drive_times` and the web directions link go to the lot when there is one. Results carry
`park_lat`, `park_lon`, `walk_miles`, `gated` and `ferry`.

| Warning | When |
|---|---|
| `Gated road` | `gated` |
| `Car ferry` | the AWS route has a `Ferry` leg (`Avoid.Ferries` is set, so only when no land route exists); with no routing, `ferry` |
`/night` returns the same as `parking` when its coordinate is a place you walk to
(`_poi_parking`), and the report's map pin goes there.

## File format (`np.savez_compressed`)

| Array | Type | Notes |
|---|---|---|
| `cells` | **uint64, sorted ascending** | H3 res-7 cell id (build-time dedup key + parity with PAD-US) |
| `lats` | float32 | the POI's true latitude — the **routing destination** |
| `lons` | float32 | the POI's true longitude |
| `name_codes` | uint32 | dictionary code per POI, index into the names list |
| `names_blob` | uint8 | utf-8 of `"\x00".join(unique_names)`; reader splits on `\x00` |
| `poi_types` | uint8 | index into `_POI_TYPE_LABELS` |
| `stop_lats`, `stop_lons` | float32 | where to park; NaN = drive to the POI itself |
| `walk_miles` | float32 | walk from the parking spot, 2 decimals |
| `gated` | bool | the road in has a gate |
| `ferry` | bool | the only road in is by car ferry; absent in older files (read as false) |

> **Why store coordinates** (unlike PAD-US, which is cell→name only): the POI *is* the
> routing destination, so we keep its real lat/lon. A res-7 cell center can be ~3 km off
> the actual lot — useless for routing. float32 ≈ 1.4 m precision, ample for a road snap.

## Runtime path (`darkhours/darksky.py`)

- `_load_poi_h3_index()` — lazy-loads once per process into a `_PoiIndex`; cached in the
  `_poi_h3_cache` module global; returns `None` (cached) if h3/numpy is missing or the file
  can't be read → `find_nearby` degrades to raw-pixel extraction. Prewarmed on the worker
  (`apps/worker/handler.py` `_prewarm`).
- `_extract_dark_sky_candidates(..., poi_index=...)` — after the dark mask is built, calls
  `_extract_poi_candidates`; if any POI hits a dark pixel, returns POIs, else raw pixels
  (or nothing with `raw_fallback=False`, which US searches use).
- `_extract_poi_candidates(...)` — bbox-prefilters the index to the search window, projects
  each POI to its raster pixel (inverse of the lat/lon `linspace` grids), keeps those whose
  pixel is dark, and emits candidate dicts (`is_poi=True`, `name`, `poi_type`, true coord).
- `_offline_tier_name` short-circuits `is_poi` candidates to their OSM name (still discards
  on a PAD-US blacklist cell — never route onto military/tribal land).
- `_aws_drive_times` routes only `is_poi` candidates.
- File resolution order (`_poi_h3_path`): `PYNIGHTSKY_POI_H3_PATH` env override →
  `<repo>/cache/osm_pois.npz` → the Lambda-zip layout path.

## Rebuilding from source

Automated, all states:

```
scripts/update_pois.sh
```

One state, from a `.pbf` you already have:

1. `pip install -r requirements-build.txt` (provides `osmium`, `h3` and `scipy`).
2. `python scripts/osm_poi_builder.py Temp/georgia-latest.osm.pbf --out Temp/poi_parts/georgia.npz`
   - **Pass 1** streams the file through a C++ `KeyFilter` and writes matched POIs plus their
     referenced nodes to a tiny intermediate pbf.
   - **Pass 2** assembles areas and node locations on the small file.
   - **Pass 3** reads lots, roads and trails near those POIs and finds the parking.
3. `python scripts/osm_poi_builder.py --merge Temp/poi_parts/*.npz` → `cache/osm_pois.npz`.
4. Commit the regenerated `cache/osm_pois.npz` (a tracked `.gitignore` exception).

## Related

- Performance context (POI-first is primarily a *relevance* change; the latency win is
  first-visit-only): [PERF_FINDNEARBY.md](PERF_FINDNEARBY.md).
- The naming tiers it feeds: `_jit_geocode_candidates` / `_offline_tier_name`; PAD-US is the
  US public-lands tier ([PADUS_INDEX.md](PADUS_INDEX.md)).
