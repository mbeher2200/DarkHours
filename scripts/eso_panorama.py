#!/usr/bin/env python3
"""Shared geometry for the ESO/S. Brunier all-sky panorama (eso0932a, CC BY 4.0).

The panorama is an equirectangular 360x180 image with the galactic center at
the image center and galactic longitude increasing leftward. Its frame is
rotated ~3.8 deg from true galactic coordinates: PANO_FROM_GAL maps a true
galactic unit vector into the panorama's frame. Used by build_mw_texture.py
and build_dso_sprites.py.

Re-derive the rotation (Kabsch fit on 20 bright stars located in the image):

    python scripts/eso_panorama.py --fit ~/.cache/pynightsky/eso0932a.jpg

Requires: pillow, numpy (dev-only).
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

import numpy as np

# Fitted with --fit on eso0932a (6000x3000 JPEG): rotation 3.80 deg, star residuals
# median 0.085 deg / max 0.20 deg. The lossless TIFF fits to within 0.01 deg of this.
PANO_FROM_GAL = np.array([
    [0.9979754, 0.0564349, -0.0293295],
    [-0.0558861, 0.9982524, 0.0192055],
    [0.0303621, -0.0175275, 0.9993853],
])

# IAU galactic -> ICRS (same matrix as apps/web/src/report/skydome/astro.ts GAL_TO_ICRS).
GAL_TO_ICRS = np.array([
    [-0.0548755604, +0.4941094279, -0.8676661490],
    [-0.8734370902, -0.4448296300, -0.1980763734],
    [-0.4838350155, +0.7469822445, +0.4559837762],
])

# Fit references: J2000 RA/Dec (deg) of the brightest, well-separated stars.
FIT_STARS = {
    "Sirius": (101.287, -16.716), "Canopus": (95.988, -52.696), "Arcturus": (213.915, 19.182),
    "Vega": (279.234, 38.784), "Capella": (79.172, 45.998), "Rigel": (78.634, -8.202),
    "Procyon": (114.825, 5.225), "Betelgeuse": (88.793, 7.407), "Achernar": (24.429, -57.237),
    "Altair": (297.696, 8.868), "Aldebaran": (68.980, 16.509), "Antares": (247.352, -26.432),
    "Spica": (201.298, -11.161), "Pollux": (116.329, 28.026), "Fomalhaut": (344.413, -29.622),
    "Deneb": (310.358, 45.280), "Regulus": (152.093, 11.967), "Acrux": (186.650, -63.099),
    "Adhara": (104.656, -28.972), "Shaula": (263.402, -37.104),
}


def lb_to_vec(l_deg: np.ndarray, b_deg: np.ndarray) -> np.ndarray:
    l, b = np.radians(l_deg), np.radians(b_deg)
    return np.stack([np.cos(b) * np.cos(l), np.cos(b) * np.sin(l), np.sin(b)], axis=-1)


def vec_to_lb(v: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    l = np.degrees(np.arctan2(v[..., 1], v[..., 0])) % 360
    b = np.degrees(np.arcsin(np.clip(v[..., 2], -1, 1)))
    return l, b


def radec_to_gal(ra_deg, dec_deg) -> np.ndarray:
    a, d = np.radians(ra_deg), np.radians(dec_deg)
    v = np.stack([np.cos(d) * np.cos(a), np.cos(d) * np.sin(a), np.sin(d)], axis=-1)
    return v @ GAL_TO_ICRS            # row vector . R  ==  R^T . v  (ICRS -> galactic)


def pano_pixel(v_gal: np.ndarray, w: int, h: int, rot: np.ndarray = PANO_FROM_GAL):
    """True galactic unit vectors -> continuous panorama pixel coords (pixel centers at .5)."""
    l, b = vec_to_lb(v_gal @ rot.T)
    x = (w / 2 - l * w / 360) % w - 0.5
    y = (90 - b) * h / 180 - 0.5
    return x, y


def sample(img: np.ndarray, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Bilinear sample of an HxWxC array; wraps in x, clamps in y."""
    h, w = img.shape[:2]
    x0 = np.floor(x).astype(int)
    y = np.clip(y, 0, h - 1)
    y0 = np.minimum(np.floor(y).astype(int), h - 2)
    fx = (x - x0)[..., None]
    fy = (y - y0)[..., None]
    x0w, x1w = x0 % w, (x0 + 1) % w
    top = img[y0, x0w] * (1 - fx) + img[y0, x1w] * fx
    bot = img[y0 + 1, x0w] * (1 - fx) + img[y0 + 1, x1w] * fx
    return top * (1 - fy) + bot * fy


def fit(path: Path) -> np.ndarray:
    """Locate FIT_STARS in the panorama and Kabsch-fit the frame rotation."""
    from PIL import Image, ImageFilter
    im = Image.open(path).convert("L").filter(ImageFilter.GaussianBlur(1.5))
    img = np.asarray(im).astype(float)
    h, w = img.shape
    names = list(FIT_STARS)
    truth = np.array([radec_to_gal(*FIT_STARS[n]) for n in names])
    rot, half = np.eye(3), 75          # start from identity with a wide search window
    keep = np.ones(len(names), bool)
    for _ in range(4):
        found = []
        for v in truth:
            x, y = pano_pixel(v, w, h, rot)
            x0, y0 = int(x) - half, int(y) - half
            win = img[max(0, y0):y0 + 2 * half, max(0, x0):x0 + 2 * half]
            iy, ix = np.unravel_index(np.argmax(win), win.shape)
            px, py = max(0, x0) + ix + 0.5, max(0, y0) + iy + 0.5
            found.append(lb_to_vec((w / 2 - px) * 360 / w, 90 - py * 180 / h))
        found = np.array(found)
        hm = truth[keep].T @ found[keep]
        u, _, vt = np.linalg.svd(hm)
        d = np.diag([1, 1, np.sign(np.linalg.det(vt.T @ u.T))])
        rot = vt.T @ d @ u.T
        res = np.degrees(np.arccos(np.clip(np.einsum("ij,ij->i", truth @ rot.T, found), -1, 1)))
        keep = res < max(0.5, 3 * np.median(res))
        half = 25
    for n, r, k in zip(names, res, keep):
        print(f"  {n:10s} {r:.3f} deg{'' if k else '  (dropped)'}")
    angle = math.degrees(math.acos((np.trace(rot) - 1) / 2))
    print(f"median {np.median(res[keep]):.3f} deg, max {res[keep].max():.3f} deg, rotation {angle:.2f} deg")
    return rot


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Fit the panorama frame rotation.")
    ap.add_argument("--fit", type=Path, required=True, help="path to eso0932a.jpg/.tif")
    q = fit(ap.parse_args().fit)
    print("PANO_FROM_GAL =", np.array2string(q, precision=7, separator=", "))
