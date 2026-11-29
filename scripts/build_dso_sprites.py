#!/usr/bin/env python3
"""Build the deep-sky image sprites served to the web sky-dome renderer.

Input:  the ESO/S. Brunier all-sky panorama (eso0932a, CC BY 4.0), lossless TIFF
        (6000x3000, ~29 MB, downloaded on demand; NOT committed), plus the JPEG
        that build_mw_texture.py uses, for the band's tone scale.
        darkhours/targets.json: positions and extents of the deep-sky targets.
Output: apps/web/public/dso.v1.png: sprite sheet, 96x96 px cells
        apps/web/public/dso.v1.json: per target {name, ra, dec, extent, sprite, field}

    python scripts/build_dso_sprites.py

Versioned filenames for the same reason as mw.v2.png (long-TTL CloudFront cache).

Each galaxy, nebula, and globular cluster becomes a north-up, east-left gnomonic
cutout (field = 1.5x its catalog extent, at least 0.6 deg), median-filtered to
drop point stars (the renderer draws catalog stars), tone-mapped exactly like
the Milky Way band, minus the band's own low-resolution rendering of the same
directions: band + sprite reproduces the full-resolution panorama without
counting the object's light twice. Open clusters get no sprite (their stars are
catalog stars); the client outlines their extent instead.

Requires: pillow, numpy (dev-only).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

import build_mw_texture as band
from eso_panorama import GAL_TO_ICRS, pano_pixel, sample, vec_to_lb

ROOT = Path(__file__).resolve().parents[1]
TIFF_URL = "https://www.eso.org/public/archives/images/original/eso0932a.tif"
TIFF_CACHE = Path.home() / ".cache" / "pynightsky" / "eso0932a.tif"
SZ = 96                  # sprite edge, px
COLS = 6
FIELD_SCALE = 1.5        # sprite field / catalog extent
FIELD_MIN_DEG = 0.6
# Catalog "cluster" targets that are globulars: unresolved to the eye, so imaged.
GLOBULARS = {"Omega Centauri", "47 Tucanae"}
DSO_TYPES = {"galaxy", "nebula", "cluster"}
# Band edge feather (deg): must match BAND_EDGE_DEG in apps/web/src/report/skydome/render.ts.
BAND_EDGE_DEG = 2.0


def fetch(url: str, path: Path) -> Path:
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url} -> {path}")
    req = urllib.request.Request(url, headers={"User-Agent": "pynightsky-build/1.0"})
    with urllib.request.urlopen(req) as r, open(path, "wb") as f:
        f.write(r.read())
    return path


def parse_ra(s: str) -> float:
    h, m, sec = (float(x) for x in re.findall(r"[\d.]+", s))
    return (h + m / 60 + sec / 3600) * 15


def parse_dec(s: str) -> float:
    d, m, sec = (float(x) for x in re.findall(r"[\d.]+", s))
    v = d + m / 60 + sec / 3600
    return -v if s.strip().startswith("-") else v


def cutout_dirs(ra: float, dec: float, field_deg: float) -> np.ndarray:
    """ICRS unit vectors of a north-up, east-left gnomonic SZ x SZ grid."""
    a0, d0 = math.radians(ra), math.radians(dec)
    c = np.array([math.cos(d0) * math.cos(a0), math.cos(d0) * math.sin(a0), math.sin(d0)])
    e = np.array([-math.sin(a0), math.cos(a0), 0.0])
    n = np.array([-math.sin(d0) * math.cos(a0), -math.sin(d0) * math.sin(a0), math.cos(d0)])
    s = 2 * math.tan(math.radians(field_deg) / 2) / SZ
    idx = np.arange(SZ) + 0.5
    xi = (SZ / 2 - idx)[None, :] * s           # columns: east (+xi) on the left
    eta = (SZ / 2 - idx)[:, None] * s          # rows: north at the top
    v = c + xi[..., None] * e + eta[..., None] * n
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tiff", type=Path, default=None, help=f"eso0932a.tif (default: download to {TIFF_CACHE})")
    ap.add_argument("--jpeg", type=Path, default=None, help=f"eso0932a.jpg (default: {band.CACHE})")
    ap.add_argument("-o", "--out", type=Path, default=ROOT / "apps" / "web" / "public" / "dso.v1")
    args = ap.parse_args()

    # The band, linear and toned, plus its tone scale: sprites share both.
    band_lin = band.band_linear(args.jpeg or band.fetch_source(band.CACHE))
    floor, scale = band.tone_params(band_lin)
    band_toned = band.tone(band_lin, floor, scale)

    Image.MAX_IMAGE_PIXELS = None
    tif = Image.open(args.tiff or fetch(TIFF_URL, TIFF_CACHE)).convert("RGB")
    src = np.asarray(tif.filter(ImageFilter.MedianFilter(5))).astype(np.float64) / 255.0
    h, w = src.shape[:2]

    targets = [t for t in json.loads((ROOT / "darkhours" / "targets.json").read_text())
               if t["type"] in DSO_TYPES]
    objects, sprites = [], []
    for t in targets:
        ra, dec = parse_ra(t["ra"]), parse_dec(t["dec"])
        extent = float(t["angular_size_arcmin"])
        imaged = t["type"] != "cluster" or t["name"] in GLOBULARS
        entry = {"name": t["name"], "ra": round(ra, 4), "dec": round(dec, 4),
                 "extent": extent, "sprite": None}
        if imaged:
            field = max(extent / 60 * FIELD_SCALE, FIELD_MIN_DEG)
            gal = cutout_dirs(ra, dec, field) @ GAL_TO_ICRS   # ICRS -> true galactic
            x, y = pano_pixel(gal, w, h)
            # Unclipped, so saturated cores keep their color after the subtraction.
            hi = band.tone(sample(src, x, y), floor, scale, clip=False)
            # The band's own rendering of these directions, feathered to 0 over the
            # last BAND_EDGE_DEG before |b| = B_MAX exactly as the renderer does.
            l, b = vec_to_lb(gal)
            bx = l / 360 * band.OUT_W - 0.5
            by = (band.B_MAX - b) / (2 * band.B_MAX) * band.OUT_H - 0.5
            edge = np.clip((band.B_MAX - np.abs(b)) / BAND_EDGE_DEG, 0, 1)
            lo = sample(band_toned, bx, by) * edge[..., None]
            detail = np.clip(hi - lo, 0, 1)
            r = np.hypot(*np.meshgrid(np.arange(SZ) - SZ / 2 + 0.5, np.arange(SZ) - SZ / 2 + 0.5)) / (SZ / 2)
            detail *= (np.clip((1.0 - r) / 0.3, 0, 1) ** 2)[..., None]      # soft round edge
            entry["sprite"] = len(sprites)
            entry["field"] = round(field, 3)
            sprites.append(detail)
        objects.append(entry)

    rows = math.ceil(len(sprites) / COLS)
    sheet = np.zeros((rows * SZ, COLS * SZ, 3))
    for o in objects:
        if o["sprite"] is not None:
            r0, c0 = divmod(o["sprite"], COLS)
            sheet[r0 * SZ:(r0 + 1) * SZ, c0 * SZ:(c0 + 1) * SZ] = sprites[o["sprite"]]
            o["sprite"] = [c0 * SZ, r0 * SZ]

    png, js = args.out.parent / f"{args.out.name}.png", args.out.parent / f"{args.out.name}.json"
    Image.fromarray((np.clip(sheet, 0, 1) * 255).round().astype(np.uint8)).save(png, optimize=True)
    js.write_text(json.dumps({"version": 1, "size": SZ, "objects": objects}, separators=(",", ":")) + "\n")
    print(f"wrote {png.name} ({len(sprites)} sprites, {png.stat().st_size // 1024} KB), "
          f"{js.name} ({len(objects)} objects)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
