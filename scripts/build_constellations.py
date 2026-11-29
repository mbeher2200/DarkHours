#!/usr/bin/env python3
"""Build the constellation/asterism figure file served to the web sky-dome renderer.

Inputs (NOT committed to this repo):
  - Stellarium's "modern" sky culture index.json (CC BY-SA 4.0):
    https://github.com/Stellarium/stellarium/blob/master/skycultures/modern/index.json
  - the HYG v4.x star database CSV (CC BY-SA 4.0), for HIP number -> J2000 RA/Dec/mag:
    https://github.com/astronexus/HYG-Database (hyg/CURRENT/hygdata_v41.csv)

Output: apps/web/public/constellations.v1.json. Regenerate with:

    python scripts/build_constellations.py ~/Downloads/index.json ~/Downloads/hygdata_v41.csv \
        -o apps/web/public/constellations.v1.json

The output filename is versioned for the same reason as stars.v1.bin: CloudFront
serves apps/web/public/ assets with a long-TTL cache policy, so any format change
must bump the suffix rather than rewrite the same path.

Format (JSON):

    {
      "version": 1,
      "stars": [[raDeg, decDeg, mag], ...],      # unique figure vertices
      "constellations": [{"id": "Ori", "name": "Orion",
                          "lines": [[i, j, k], ...],   # polylines of star indices
                          "label": [raDeg, decDeg]}, ...],
      "asterisms": [{"id": "BDr", "name": "Big Dipper", "lines": [...], "label": [...]}, ...],
                                                  # label-only entries have "lines": []
      "pointers": [{"id": "PtP", "lines": [...]}, ...]   # star-hop guide rays
    }

Asterisms are a curated subset of Stellarium's list: well-known naked-eye
patterns, minus those that only repeat a constellation's own figure (the W of
Cassiopeia, the Kite of Bootes). Label-only entries name compact naked-eye
groups too small for lines (the Pleiades span ~1 deg). Pointers are the classic
star-hops.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

# Stellarium asterism id -> display name.
ASTERISMS = {
    "BDr": "Big Dipper",
    "LDr": "Little Dipper",
    "STr": "Summer Triangle",
    "NCr": "Northern Cross",
    "GSP": "Great Square",
    "WTr": "Winter Triangle",
    "WHx": "Winter Hexagon",
    "OrB": "Orion's Belt",
    "Tea": "Teapot",
    "KSt": "Keystone",
    "SpT": "Spring Triangle",
    "Sic": "Sickle",
    "Cir": "Circlet",
    "FCr": "False Cross",
    "Ptr": "Pointers",
}

# Label-only asterisms: id -> (display name, HIP members whose centroid anchors the label).
LABEL_ONLY = {
    # Alcyone, Atlas, Electra, Maia, Merope, Taygeta
    "Ple": ("Pleiades", [17702, 17847, 17499, 17573, 17608, 17531]),
}

# Star-hop guide rays, as HIP polylines.
POINTERS = {
    "PtP": [[53910, 54061, 11767]],      # Merak -> Dubhe -> Polaris
    "ArA": [[67301, 69673, 65474]],      # Alkaid -> Arcturus -> Spica
    "BtS": [[26727, 32349]],             # Alnitak -> Sirius
    "BtP": [[25930, 21421, 17702]],      # Mintaka -> Aldebaran -> Pleiades (Alcyone)
    "CtP": [[60718, 2021]],              # Acrux -> beta Hydri, across the south pole
}

# A split figure (Serpens Caput/Cauda) has its centroid in the gap between its
# parts, on a neighbor: when the centroid is this far from every star of a
# figure with disconnected parts, anchor the label on the largest part. Crosses
# (Crux) are two disjoint bars too, but their centroid sits among their stars.
LABEL_DRIFT_DEG = 6.0


def read_hip(csv_path: Path) -> dict[int, tuple[float, float, float]]:
    out: dict[int, tuple[float, float, float]] = {}
    with csv_path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                hip = int(row["hip"])
                ra = float(row["ra"]) * 15.0  # HYG stores decimal hours
                dec = float(row["dec"])
                mag = float(row["mag"])
            except (ValueError, KeyError):
                continue
            out[hip] = (ra % 360.0, dec, mag)
    return out


def unit(ra: float, dec: float) -> tuple[float, float, float]:
    r, d = math.radians(ra), math.radians(dec)
    return (math.cos(d) * math.cos(r), math.cos(d) * math.sin(r), math.sin(d))


def ang(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    dot = max(-1.0, min(1.0, a[0] * b[0] + a[1] * b[1] + a[2] * b[2]))
    return math.degrees(math.acos(dot))


def centroid(pts: list[tuple[float, float]]) -> tuple[float, float]:
    x = y = z = 0.0
    for ra, dec in pts:
        u = unit(ra, dec)
        x, y, z = x + u[0], y + u[1], z + u[2]
    n = math.sqrt(x * x + y * y + z * z)
    return (math.degrees(math.atan2(y, x)) % 360.0, math.degrees(math.asin(z / n)))


class Builder:
    def __init__(self, hip: dict[int, tuple[float, float, float]]):
        self.hip = hip
        self.index: dict[int, int] = {}
        self.stars: list[list[float]] = []

    def vertex(self, h: int) -> int:
        if h not in self.index:
            if h not in self.hip:
                raise KeyError(f"HIP {h} not in the HYG catalog")
            ra, dec, mag = self.hip[h]
            self.index[h] = len(self.stars)
            self.stars.append([round(ra, 3), round(dec, 3), round(mag, 2)])
        return self.index[h]

    def figure(self, lines: list[list[int]]) -> list[list[int]]:
        out = []
        for poly in lines:
            if any(not isinstance(h, int) for h in poly):
                raise ValueError(f"non-HIP vertex in {poly}")
            out.append([self.vertex(h) for h in poly])
        return out

    def label(self, lines: list[list[int]], name: str) -> list[float]:
        pts = [(self.stars[i][0], self.stars[i][1]) for i in sorted({i for p in lines for i in p})]
        c = centroid(pts)
        parts = components(lines)
        nearest = min(ang(unit(*c), unit(*p)) for p in pts)
        if len(parts) > 1 and nearest > LABEL_DRIFT_DEG:
            main = max(parts, key=len)
            c = centroid([(self.stars[i][0], self.stars[i][1]) for i in sorted(main)])
            print(f"  label for {name}: split figure, anchored on its largest part", file=sys.stderr)
        return [round(c[0], 2), round(c[1], 2)]


def components(lines: list[list[int]]) -> list[set[int]]:
    """Connected vertex sets of a figure (polylines sharing a star are joined)."""
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for poly in lines:
        for a, b in zip(poly, poly[1:]):
            parent[find(a)] = find(b)
    groups: dict[int, set[int]] = {}
    for i in list(parent):
        groups.setdefault(find(i), set()).add(i)
    return list(groups.values())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("skyculture", type=Path, help="Stellarium skycultures/modern/index.json")
    ap.add_argument("csv", type=Path, help="HYG v4.x CSV (e.g. hygdata_v41.csv)")
    ap.add_argument("-o", "--out", type=Path, required=True, help="output .json path")
    args = ap.parse_args()

    culture = json.loads(args.skyculture.read_text(encoding="utf-8"))
    b = Builder(read_hip(args.csv))

    constellations = []
    for c in culture["constellations"]:
        cid = c["id"].split()[-1]
        name = c["common_name"].get("native") or c["common_name"]["english"]
        lines = b.figure(c["lines"])
        constellations.append({"id": cid, "name": name, "lines": lines, "label": b.label(lines, name)})

    by_id = {a["id"].split()[-1]: a for a in culture["asterisms"]}
    asterisms = []
    for aid, name in ASTERISMS.items():
        lines = b.figure(by_id[aid]["lines"])
        asterisms.append({"id": aid, "name": name, "lines": lines, "label": b.label(lines, name)})

    for aid, (name, members) in LABEL_ONLY.items():
        c = centroid([b.hip[h][:2] for h in members])
        asterisms.append({"id": aid, "name": name, "lines": [], "label": [round(c[0], 2), round(c[1], 2)]})

    pointers = [{"id": pid, "lines": b.figure(lines)} for pid, lines in POINTERS.items()]

    # Self-check: 88 IAU figures, every vertex index in range, every polyline drawable.
    assert len(constellations) == 88, f"expected 88 constellations, got {len(constellations)}"
    for fig in constellations + asterisms + pointers:
        for poly in fig["lines"]:
            assert len(poly) >= 2 and all(0 <= i < len(b.stars) for i in poly), fig["id"]

    payload = {
        "version": 1,
        "stars": b.stars,
        "constellations": constellations,
        "asterisms": asterisms,
        "pointers": pointers,
    }
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    args.out.write_text(text + "\n", encoding="utf-8")
    segs = sum(len(p) - 1 for f in constellations for p in f["lines"])
    print(
        f"wrote {args.out}: {len(constellations)} constellations ({segs} segments), "
        f"{len(asterisms)} asterisms, {len(pointers)} pointers, {len(b.stars)} stars, "
        f"{len(text.encode()):,} bytes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
