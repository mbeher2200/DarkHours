# Lake Mask

`cache/lake_mask.npz` lists the 15-arc-second cells whose center is on a lake.
`find_nearby` uses it to keep search results off open inland water. `global-land-mask`
covers oceans only and reports the Great Lakes as land.

| | |
|---|---|
| Source | HydroLAKES v1.0 polygons (CC BY 4.0) |
| Builder | `scripts/build_lake_mask.py` (numpy only) |
| Runtime | `darksky._load_lake_mask`, `darksky._LakeMask.contains` |
| Size | 2.1 MB on disk, 9.3 MB in memory, 927,558 runs, 13,590 lakes |
| Shipped in | worker zip, `Dockerfile.worker` |
| Path override | `PYNIGHTSKY_LAKE_MASK_PATH` |
| File missing | ocean-only filtering |

## Which lakes are in it

- Area of 10 km² or more.
- Mean depth of 1 m or more. Shallower records are mostly salt flats (Bonneville, Uyuni).
- Natural lakes under 50 km²: mean depth of 3 m or more. Excludes small desert playas.
- Not in `DRY_LAKE_IDS`: usually-dry lakes with a deeper listed value (Sevier, Eyre, Tuz).

A cell is included when its center is in water, since the center is the coordinate a raw
result carries. Shoreline and island cells with their center on land are not included.

## Where it applies

| Path | Rule |
|---|---|
| Raw pixels ("Remote" results and `best_available`, outside the US) | dropped at query time if the pixel is a mask cell |
| OSM POIs | dropped at index build time if there is no land within 1 km (`osm_poi_builder._in_open_water`) |
| Light domes | not applied |
| `darksky.lookup` | not applied |

POIs on islands too small for the mask are listed in `osm_poi_builder._ISLAND_POIS`.

## File format (`np.savez_compressed`)

| Array | Type | Notes |
|---|---|---|
| `start_deltas` | uint32 | deltas of the sorted run starts; flat index = row * width + col |
| `lengths` | uint16 | cells per run |
| `grid` | float64 | west, north, cells per degree, width, height (same grid as VIIRS) |

## Rebuild

Download `HydroLAKES_polys_v10_shp.zip` (820 MB) from
<https://data.hydrosheds.org/file/hydrolakes/HydroLAKES_polys_v10_shp.zip> into `Temp/`, then:

```bash
python scripts/build_lake_mask.py Temp/HydroLAKES_polys_v10_shp.zip
python scripts/osm_poi_builder.py --prune-lakes
python -m pytest -q tests/test_lake_mask.py
```
