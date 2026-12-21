"""
Build cache/lake_mask.npz: the 15-arc-second cells whose center is on a lake.

find_nearby uses it to drop search results that sit on open inland water
(global-land-mask only knows about oceans). The center is what counts because it is the
coordinate a result carries. A shoreline or island cell with its center on land stays land.

--- GETTING THE SOURCE DATA ---

HydroLAKES v1.0 polygons, shapefile zip (~820 MB). Build time only.
https://data.hydrosheds.org/file/hydrolakes/HydroLAKES_polys_v10_shp.zip

--- USAGE ---

    python scripts/build_lake_mask.py Temp/HydroLAKES_polys_v10_shp.zip
    # output → cache/lake_mask.npz  (committed via a .gitignore exception)

Needs numpy only. The zip is streamed, never extracted.

--- LICENSE / ATTRIBUTION ---

HydroLAKES is licensed CC BY 4.0 (Messager et al., 2016, Nature Communications 7:13603).
Credit lives in docs/ACKNOWLEDGMENTS.md. See docs/LAKE_MASK.md.
"""

import argparse
import os
import struct
import zipfile
from pathlib import Path

import numpy as np

OUT_FILE = os.path.join("cache", "lake_mask.npz")

# Same absolute grid as the VIIRS raster (gridraster "viirs"), so a VIIRS pixel is exactly
# one mask cell. The file stores these; darksky reads them from it.
WEST, NORTH = -180.0, 75.0
CELLS_PER_DEG = 240
WIDTH, HEIGHT = 86400, 33600

MIN_AREA_KM2 = 10.0

# HydroLAKES also maps salt flats and playas, which are drivable ground. Skip a record whose
# mean depth is under a metre, plus these Hylak_ids that are usually dry despite a deeper value.
MIN_DEPTH_M = 1.0
# Small desert playas are listed at 1-3 m, so a natural lake under this area must be deeper.
SMALL_NATURAL_KM2 = 50.0
SMALL_NATURAL_MIN_DEPTH_M = 3.0
DRY_LAKE_IDS = frozenset({
    782, 785, 9179,             # Great Salt Lake Desert, UT
    793,                        # Sevier Lake, UT
    771, 774,                   # Harney Lake, Summer Lake, OR
    779, 9152, 789,             # Surprise Valley alkali lakes, Honey Lake, CA
    174,                        # Sua Pan, Botswana
    175, 178,                   # Lake Eyre, Lake Gairdner, Australia
    133, 140, 150,              # Kaydak, Kazakhstan; Tuz, Turkey; Goud-e-Zareh, Afghanistan
})


def _exact(f, n: int) -> bytes:
    buf = f.read(n)
    if len(buf) != n:
        raise EOFError(f"wanted {n} bytes, got {len(buf)}")
    return buf


def read_attributes(f) -> "tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]":
    """(Hylak_id, area km², mean depth m, type) per record from a HydroLAKES .dbf stream.
    Type 1 is a natural lake, 2 a reservoir, 3 a dam-controlled lake."""
    n_rec, header_len, rec_len = struct.unpack("<IHH", _exact(f, 32)[4:12])
    fields, offset = {}, 1      # byte 0 of each record is the deletion flag
    desc = _exact(f, header_len - 32)
    for i in range(0, len(desc) - 31, 32):
        if desc[i] == 0x0D:
            break
        name = desc[i:i + 11].split(b"\0")[0].decode("ascii")
        fields[name] = slice(offset, offset + desc[i + 16])
        offset += desc[i + 16]
    ids, types = np.empty(n_rec, np.int64), np.empty(n_rec, np.int64)
    areas, depths = np.empty(n_rec), np.empty(n_rec)
    for i in range(n_rec):
        rec = _exact(f, rec_len)
        ids[i] = int(rec[fields["Hylak_id"]])
        areas[i] = float(rec[fields["Lake_area"]])
        depths[i] = float(rec[fields["Depth_avg"]])
        types[i] = int(rec[fields["Lake_type"]])
    return ids, areas, depths, types


def select_lakes(ids, areas, depths, types, min_area: float = MIN_AREA_KM2) -> "np.ndarray":
    """Bool per record: big enough, and not a salt flat or playa."""
    min_depth = np.where((types == 1) & (areas < SMALL_NATURAL_KM2),
                         SMALL_NATURAL_MIN_DEPTH_M, MIN_DEPTH_M)
    return (areas >= min_area) & (depths >= min_depth) & ~np.isin(ids, list(DRY_LAKE_IDS))


def iter_polygons(f, wanted: "np.ndarray"):
    """Yield (record_index, [ring (n, 2) lon/lat arrays]) for wanted .shp records."""
    _exact(f, 100)
    for i in range(wanted.size):
        _, words = struct.unpack(">ii", _exact(f, 8))
        body = _exact(f, words * 2)
        if not wanted[i]:
            continue
        if struct.unpack("<i", body[:4])[0] != 5:
            continue                                    # null shape
        n_parts, n_points = struct.unpack("<ii", body[36:44])
        parts = np.frombuffer(body, "<i4", n_parts, 44)
        pts = np.frombuffer(body, "<f8", n_points * 2, 44 + 4 * n_parts).reshape(-1, 2)
        yield i, np.split(pts, parts[1:])


def rasterize(rings: list) -> "tuple[np.ndarray, np.ndarray]":
    """Runs of cells whose center is in this lake: (flat start index int64, length int64).

    Even-odd fill along the line through each row's cell centers, so islands (inner rings)
    are holes.
    """
    # Cell units, shifted so cell centers fall on whole numbers. x grows east, y south.
    p0 = np.concatenate([r[:-1] for r in rings])
    p1 = np.concatenate([r[1:] for r in rings])
    x0, x1 = (p0[:, 0] - WEST) * CELLS_PER_DEG - 0.5, (p1[:, 0] - WEST) * CELLS_PER_DEG - 0.5
    y0, y1 = (NORTH - p0[:, 1]) * CELLS_PER_DEG - 0.5, (NORTH - p1[:, 1]) * CELLS_PER_DEG - 0.5

    # Each edge crosses rows [first, last).
    first = np.clip(np.ceil(np.minimum(y0, y1)), 0, HEIGHT).astype(np.int64)
    last = np.clip(np.ceil(np.maximum(y0, y1)), 0, HEIGHT).astype(np.int64)
    count = last - first
    edge = np.repeat(np.arange(count.size), count)
    row = first[edge] + np.arange(edge.size) - np.repeat(np.cumsum(count) - count, count)
    t = (row - y0[edge]) / (y1[edge] - y0[edge])
    x = x0[edge] + t * (x1[edge] - x0[edge])
    order = np.lexsort((x, row))
    row, x = row[order], x[order]

    # Consecutive crossings on a row bound water. Keep the centers inside each interval.
    begin = np.clip(np.ceil(x[0::2]), 0, WIDTH).astype(np.int64)
    end = np.clip(np.ceil(x[1::2]), 0, WIDTH).astype(np.int64)
    keep = end > begin
    return row[0::2][keep] * WIDTH + begin[keep], (end - begin)[keep]


def merge_runs(starts: "np.ndarray", lengths: "np.ndarray") -> "tuple[np.ndarray, np.ndarray]":
    """Sort runs and join the ones that overlap or touch within a row."""
    order = np.argsort(starts, kind="stable")
    starts, ends = starts[order], (starts + lengths)[order]
    reach = np.maximum.accumulate(ends)
    fresh = np.ones(starts.size, bool)
    fresh[1:] = (starts[1:] > reach[:-1]) | (starts[1:] % WIDTH == 0)
    idx = np.flatnonzero(fresh)
    out_ends = reach[np.append(idx[1:] - 1, starts.size - 1)] if starts.size else reach
    return starts[idx], out_ends - starts[idx]


def encode_lake_npz(out_path, starts: "np.ndarray", lengths: "np.ndarray") -> None:
    """Write sorted runs. Starts are stored as deltas, which compress better."""
    if lengths.size and int(lengths.max()) > np.iinfo(np.uint16).max:
        raise ValueError("run too long for uint16")
    np.savez_compressed(
        out_path,
        start_deltas=np.diff(starts, prepend=0).astype(np.uint32),
        lengths=lengths.astype(np.uint16),
        grid=np.array([WEST, NORTH, CELLS_PER_DEG, WIDTH, HEIGHT], np.float64),
    )


def build(zip_path: str, out_path: str = OUT_FILE, min_area: float = MIN_AREA_KM2) -> None:
    with zipfile.ZipFile(zip_path) as z:
        member = {Path(n).suffix: n for n in z.namelist()}
        with z.open(member[".dbf"]) as f:
            wanted = select_lakes(*read_attributes(f), min_area)
        print(f"{int(wanted.sum()):,} of {wanted.size:,} lakes selected "
              f"(>= {min_area:g} km², not a salt flat)", flush=True)
        starts, lengths = [], []
        with z.open(member[".shp"]) as f:
            for _i, rings in iter_polygons(f, wanted):
                a, n = rasterize(rings)
                starts.append(a)
                lengths.append(n)
    s, n = merge_runs(np.concatenate(starts), np.concatenate(lengths))
    encode_lake_npz(out_path, s, n)
    print(f"{s.size:,} runs, {int(n.sum()):,} cells → {out_path} "
          f"({os.path.getsize(out_path) / 1024:.0f} KB)")


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("zip", type=Path, help="HydroLAKES_polys_v10_shp.zip")
    ap.add_argument("--out", default=OUT_FILE)
    ap.add_argument("--min-area", type=float, default=MIN_AREA_KM2, help="km² (default %(default)s)")
    args = ap.parse_args(argv)
    if not args.zip.exists():
        ap.error(f"input file not found: {args.zip}")
    build(str(args.zip), args.out, args.min_area)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
