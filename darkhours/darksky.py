#!/usr/bin/env python3
"""
Light pollution lookup using a two-tier hybrid data strategy.

Primary   — VIIRS Black Marble 2025 (lightpollutionmap.info)
  Raw satellite radiance in nW/cm²/sr.  Current data (2025) picks up
  post-2016 light growth.  Used whenever the pixel has a measurable signal.

Fallback  — Falchi New World Atlas 2016 (GFZ Potsdam)
  Radiative-transfer / Mie-scattering model of artificial sky luminance
  in mcd/m².  Used when VIIRS returns 0 (below the ~0.2 nW/cm²/sr
  detection floor), i.e. for genuinely dark rural sites.  The physical
  model propagates city-glow from all surrounding sources, so dark sites
  get non-zero, distinguishable values — Bortle 1 / 2 / 3 can be told
  apart, unlike with raw VIIRS.

Rationale: light pollution only increases over time.  If VIIRS 2025
shows a measurable signal, the site is bright now and VIIRS is the most
current reading.  If VIIRS shows zero, the site is still dark as of 2023
and Falchi's physical model gives the best available classification.

SQM conversions
  VIIRS  : SQM ≈ 21.7 − 2.5 × log10(L + 0.6)       (L in nW/cm²/sr)
  Falchi : SQM = 22.08 − 2.5 × log10((La+0.252)/0.252)  (La in mcd/m²)
"""

import contextlib
import io
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from . import cache
from . import circuit_breaker as _cb
from . import feature_flags as _ff
from . import ports
from . import provider_health as _ph
from . import rate_limiter as _rl
from . import _http

log = logging.getLogger(__name__)

# global-land-mask materialises a (21600, 43200) bool array (~933 MB) at import, so it is
# loaded on first use instead. Only find_nearby needs it, yet both Lambdas paid it during
# init. _glm/_HAS_GLM stay module-level and writable because tests monkeypatch both.
_glm = None
_HAS_GLM = True          # optimistic; flipped to False if the package turns out to be absent
_glm_lock = threading.Lock()


def _land_mask_mod():
    """Return global_land_mask.globe, importing it on first use.

    Returns None (and flips ``_HAS_GLM``) when the package is missing. Callers must test
    ``_HAS_GLM`` *before* calling this, so a monkeypatched False short-circuits without
    triggering the import.
    """
    global _glm, _HAS_GLM
    if _glm is None and _HAS_GLM:
        with _glm_lock:
            if _glm is None and _HAS_GLM:
                try:
                    from global_land_mask import globe
                    _glm = globe
                except ImportError:
                    _HAS_GLM = False
                    log.warning(
                        "global-land-mask not installed; water pre-filtering disabled. "
                        "Run `pip install global-land-mask` to enable early water coordinate filtering."
                    )
    return _glm

_HAS_H3 = False
try:
    import h3 as _h3_lib
    _HAS_H3 = True
except ImportError:
    log.warning("h3 not installed; PAD-US Tier-1 spatial filter disabled.")

# ---------------------------------------------------------------------------
# Data-source constants
# ---------------------------------------------------------------------------

_CACHE_DIR = Path.home() / ".darkhours"

# VIIRS Black Marble 2025
_VIIRS_ZIP_URL = "https://www2.lightpollutionmap.info/data/v2/viirs_2025_raw.zip"
_VIIRS_TIF     = _CACHE_DIR / "viirs_2025_raw.tif"

# Falchi World Atlas 2016
_FALCHI_ZIP_URL = ("https://datapub.gfz-potsdam.de/download/"
                   "10.5880.GFZ.1.4.2016.001/World_Atlas_2015.zip")
_FALCHI_TIF     = _CACHE_DIR / "world_atlas_2016.tif"

# Tiled raw-binary grids (built once from the GeoTIFFs above by gridbuild; read at
# runtime by gridraster with numpy+boto3 only — no rasterio/GDAL). The local backend
# builds these on first use; the aws backend reads the same-named pair from S3.
_GRID_DIR    = _CACHE_DIR / "grid"
_VIIRS_GRID  = _GRID_DIR / "viirs_2025"
_FALCHI_GRID = _GRID_DIR / "world_atlas_2016"

# Falchi natural-sky reference (airglow + zodiacal light + integrated starlight)
_L_NATURAL   = 0.252   # mcd/m²
_SQM_NATURAL = 22.08   # mag/arcsec²

# Decimal places the payload `sqm` carries. Classification runs on the unrounded value;
# this is the display quantum only. At 1 dp the rendered figure lands exactly on a _BORTLE
# threshold (all of which are 1 dp) often enough to read as the neighbouring class; 2 dp
# reduces that to ~1.2% of CONUS pixels. Below the model's ±0.5–1.0 mag/arcsec² accuracy
# either way — this governs presentation, not precision.
_SQM_DISPLAY_DP = 2

# Correction factor applied to Falchi luminance values before computing SQM.
# The Falchi 2016 atlas is built on DMSP-OLS data (~2014), which reads 2–5×
# lower than VIIRS for the same sites (Kyba et al. 2017).  At dark-sky sites
# (La < 0.1 mcd/m²) the model also underestimates long-range city-glow
# propagation.  A factor of 3 brings calibration-site results in line with
# reported observer SQM measurements and IDA dark-sky park classifications.
# Only applied in the Falchi fallback path; VIIRS readings are unaffected.
_FALCHI_SCALE = 3.0

# Bortle class boundaries (minimum SQM, darkest first).
# Thresholds aligned with the djlorenz zone system and commonly cited
# SQM equivalents (Bortle 2001; Cinzano et al. 2001; Sky & Telescope):
#   Class 1 requires SQM ≥ 22.0 — zodiacal light casts shadows, M33 naked-eye.
#   Class 2 requires SQM ≥ 21.7 — airglow faintly visible, IDA Dark Sky Parks.
_BORTLE = [
    (22.0, 1, "Exceptional dark sky"),
    (21.7, 2, "Truly dark sky"),
    (21.3, 3, "Rural sky"),
    (20.8, 4, "Rural/suburban transition"),
    (20.0, 5, "Suburban sky"),
    (19.1, 6, "Bright suburban sky"),
    (18.0, 7, "Suburban/urban transition"),
    (17.0, 8, "City sky"),
    ( 0.0, 9, "Inner city sky"),
]

# djlorenz Light Pollution Index zones (minimum SQM to reach this zone, darkest first).
# Zone 0 = essentially natural sky (SQM > 21.99).  Each half-zone step = √3 × more
# artificial light, starting from LPI = 1.0 at the 3b/4a boundary (SQM 21.25).
# Reference: https://djlorenz.github.io/astronomy/lp/bortle.html
_LORENZ_ZONES = [
    (21.99, "1a"),
    (21.93, "1b"),
    (21.89, "2a"),
    (21.81, "2b"),
    (21.69, "3a"),
    (21.51, "3b"),
    (21.25, "4a"),
    (20.91, "4b"),
    (20.50, "5a"),
    (20.02, "5b"),
    (19.50, "6a"),
    (18.95, "6b"),
    (18.38, "7a"),
    (17.80, "7b"),
]


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------

def _download(label: str, zip_url: str, tif_path: Path,
              show_progress: bool = True) -> None:
    """Download and extract a GeoTIFF zip if not already cached."""
    if tif_path.exists():
        return

    _CACHE_DIR.mkdir(parents=True, exist_ok=True)

    if show_progress:
        print(f"Downloading {label} …")
        print(f"  Source: {zip_url}")

    try:
        with _http.urlopen(zip_url, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length", 0))
            buf   = io.BytesIO()
            downloaded = 0
            chunk_size = 1 << 20
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                buf.write(chunk)
                downloaded += len(chunk)
                if show_progress and total:
                    pct = downloaded / total * 100
                    print(f"\r  {downloaded >> 20} / {total >> 20} MB  ({pct:.0f}%)",
                          end="", flush=True)
    except Exception as e:
        raise RuntimeError(f"{label} download failed: {e}") from e

    if show_progress:
        print()

    buf.seek(0)
    with zipfile.ZipFile(buf) as zf:
        tif_names = [n for n in zf.namelist() if n.lower().endswith(".tif")]
        if not tif_names:
            raise RuntimeError(f"No .tif in {label} archive.")
        log.debug("Extracting %s → %s", tif_names[0], tif_path)
        with zf.open(tif_names[0]) as src, open(tif_path, "wb") as dst:
            dst.write(src.read())

    if show_progress:
        print(f"  Saved: {tif_path}")


def _download_viirs(show_progress: bool = True) -> None:
    _download("VIIRS 2025 light pollution data",
              _VIIRS_ZIP_URL, _VIIRS_TIF, show_progress)


def _download_falchi(show_progress: bool = True) -> None:
    _download("Falchi World Atlas 2016",
              _FALCHI_ZIP_URL, _FALCHI_TIF, show_progress)


class _GridRasterSource:
    """Shared ``sample``/``read_window`` over a per-dataset tiled raw-binary grid.

    Subclasses provide ``_grid(dataset) -> gridraster.GridArray`` (cached). Both
    operations preserve the legacy contract: ``sample`` returns nodata/out-of-bounds
    → 0.0, negatives → 0, ``None`` on read error; ``read_window`` returns a float64
    array (row 0 = max_lat, col 0 = min_lon), boundless-filled 0.0, nodata/neg
    clamped, with an optional bilinear ``out_shape`` resample.
    """

    def __init__(self):
        self._grids: dict[str, object] = {}

    def _grid(self, dataset: str):                     # pragma: no cover - abstract
        raise NotImplementedError

    def sample(self, dataset: str, lat: float, lon: float) -> float | None:
        g = self._grid(dataset)
        return g.sample(lat, lon)

    def read_window(self, dataset: str, min_lat: float, max_lat: float,
                    min_lon: float, max_lon: float,
                    out_shape: "tuple[int, int] | None" = None) -> "np.ndarray | None":
        g = self._grid(dataset)
        return g.read_window(min_lat, max_lat, min_lon, max_lon, out_shape=out_shape)

    def grid_meta(self, dataset: str) -> "tuple[float, float, float, float]":
        """(west, north, x_res, y_res) — *dataset*'s fixed absolute georeferencing.

        Lets callers reconstruct pixel-center lat/lon labels anchored to the same
        origin ``read_window`` uses internally (see ``_window_pixel_grid``), instead
        of each window recomputing labels relative to its own bounds.
        """
        g = self._grid(dataset)
        return g.west, g.north, g.x_res, g.y_res


class LocalRasterSource(_GridRasterSource):
    """Local RasterSource: download the raw GeoTIFF then build the tiled grid on
    first use, and read it with ``gridraster`` (memmap).

    ``rasterio`` is required only for the one-time build (a local/build-only
    dependency — ``pip install -r requirements-build.txt``); it is NOT needed for
    runtime reads and is absent from the Lambda image.
    """

    _DATASETS = {
        "viirs":  (_download_viirs,  _VIIRS_TIF,  _VIIRS_GRID),
        "falchi": (_download_falchi, _FALCHI_TIF, _FALCHI_GRID),
    }

    def _grid(self, dataset: str):
        cached = self._grids.get(dataset)
        if cached is not None:
            return cached
        try:
            downloader, tif_path, grid_prefix = self._DATASETS[dataset]
        except KeyError:
            raise ValueError(f"Unknown raster dataset: {dataset!r}")

        from . import gridraster
        if not (grid_prefix.with_suffix(".bin").exists()
                and grid_prefix.with_suffix(".json").exists()):
            downloader(show_progress=True)             # ensure the raw GeoTIFF is present
            from . import gridbuild
            try:
                gridbuild.build(tif_path, grid_prefix, dataset)
            except ImportError as e:
                raise RuntimeError(
                    "Building the light-pollution grid requires rasterio "
                    "(local/build-only). Install it with: "
                    "pip install -r requirements-build.txt"
                ) from e

        g = gridraster.open_local(grid_prefix)
        self._grids[dataset] = g
        return g


class S3RasterSource(_GridRasterSource):
    """AWS RasterSource: range-read the tiled grid (``{key}.bin``/``{key}.json``)
    from S3 in place via boto3 — nothing is downloaded.

    The bucket comes from ``PYNIGHTSKY_RASTER_BUCKET`` (kept out of source so the
    public repo carries no bucket name); credentials/region resolve from the
    standard AWS environment (task role in the cloud, ``AWS_PROFILE`` locally).
    """

    _KEYS = {
        "viirs":  "viirs_2025",
        "falchi": "world_atlas_2016",
    }

    # Hardcoded grid parameters — eliminates the per-dataset JSON GET on cold container.
    # Regenerate if the source GeoTIFFs are replaced (update _VIIRS_ZIP_URL /
    # _FALCHI_ZIP_URL and re-run scripts/build_raster_grid.py to get new values).
    _GRID_META = {
        "viirs": {
            "dataset": "viirs", "width": 86400, "height": 33600, "tile_size": 512,
            "tiles_x": 169, "tiles_y": 66, "tile_bytes": 1048576, "dtype": "float32",
            "nodata": -999.9000244140625, "fill": 0.0,
            "west": -180.0, "north": 75.0,
            "x_res": 0.004166666666666667, "y_res": 0.004166666666666667,
            "bin_bytes": 11695816704,
        },
        "falchi": {
            "dataset": "falchi", "width": 43200, "height": 17406, "tile_size": 512,
            "tiles_x": 85, "tiles_y": 34, "tile_bytes": 1048576, "dtype": "float32",
            "nodata": -3.4028234663852886e+38, "fill": 0.0,
            "west": -180.00000000000003, "north": 85.0541668645001,
            "x_res": 0.008333330000000002, "y_res": 0.008333330000000002,
            "bin_bytes": 3030384640,
        },
    }

    def __init__(self, bucket: str | None = None):
        super().__init__()
        self._bucket = bucket
        self._client = None
        self._client_lock = threading.Lock()

    @property
    def bucket(self) -> str:
        # Resolved lazily (like DynamoCache's table) so constructing the backend
        # for a cache-only operation doesn't require the raster bucket env var.
        b = self._bucket or os.environ.get("PYNIGHTSKY_RASTER_BUCKET")
        if not b:
            raise RuntimeError(
                "PYNIGHTSKY_RASTER_BUCKET is not set — required for the 'aws' "
                "raster backend (the S3 bucket holding the grids)."
            )
        return b

    def _s3(self):
        # Double-checked locking guards the one-time construction — mirrors
        # _location()/_georoutes() below. viirs, falchi, and the conditional dome
        # fetch can all race in here on a cold container's first request.
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    import boto3
                    from botocore.config import Config
                    # Both datasets' tile pools (PYNIGHTSKY_GRID_WORKERS each) share
                    # this one client; the boto3 default of 10 is smaller than the
                    # peak fan-out (2 datasets x 8 tile workers + the conditional
                    # dome fetch) and logs "Connection pool is full" churn. 32
                    # covers the worst case; in-region A/B showed it removes the
                    # churn and tightens raster-read tails.
                    pool = 32
                    _pool_env = os.environ.get("PYNIGHTSKY_S3_POOL")
                    if _pool_env:
                        try:
                            pool = int(_pool_env)
                        except ValueError:
                            log.warning(
                                "PYNIGHTSKY_S3_POOL=%r is not an integer — using "
                                "default %d", _pool_env, pool,
                            )
                    self._client = boto3.client(
                        "s3",
                        # Same latency bounds as _location()/_georoutes() — a
                        # stalled tile GET surfaces in ~12s instead of botocore's
                        # 60s default, matching this PR's own "tighten the tails"
                        # goal instead of undercutting it.
                        config=Config(
                            max_pool_connections=pool,
                            connect_timeout=2.0,
                            read_timeout=10.0,
                            retries={"total_max_attempts": 2, "mode": "adaptive"},
                        ),
                    )
        return self._client

    def _grid(self, dataset: str):
        cached = self._grids.get(dataset)
        if cached is not None:
            return cached
        try:
            key_prefix = self._KEYS[dataset]
        except KeyError:
            raise ValueError(f"Unknown raster dataset: {dataset!r}")
        from . import gridraster
        g = gridraster.open_s3(self.bucket, key_prefix, client=self._s3(),
                               meta=self._GRID_META.get(dataset))
        self._grids[dataset] = g
        return g


# ---------------------------------------------------------------------------
# Raster sampling
# ---------------------------------------------------------------------------

def _viirs_radiance(lat: float, lon: float) -> float | None:
    """Return VIIRS 2025 radiance (nW/cm²/sr); builds/opens the grid on first use."""
    try:
        value = ports.get_backend().raster_source.sample("viirs", lat, lon)
    except Exception as e:
        log.warning("VIIRS lookup failed: %s", e)
        return None
    if value is not None:
        log.debug("VIIRS radiance at (%.4f, %.4f): %.3f nW/cm²/sr", lat, lon, value)
    return value


def _falchi_luminance(lat: float, lon: float) -> float | None:
    """Return Falchi 2016 artificial luminance (mcd/m²); builds/opens on first use."""
    try:
        value = ports.get_backend().raster_source.sample("falchi", lat, lon)
    except Exception as e:
        log.warning("Falchi lookup failed: %s", e)
        return None
    if value is not None:
        log.debug("Falchi luminance at (%.4f, %.4f): %.4f mcd/m²", lat, lon, value)
    return value


# ---------------------------------------------------------------------------
# SQM / Bortle conversions
# ---------------------------------------------------------------------------

def radiance_to_sqm(radiance_nw: float) -> float:
    """
    VIIRS empirical regression (nW/cm²/sr → mag/arcsec²).
        SQM ≈ 21.7 − 2.5 × log10(L + 0.6)
    The 0.6 offset represents natural airglow in the VIIRS band.
    Accuracy: ±0.5–1.0 mag/arcsec² (one Bortle class).

    Returns the unrounded regression value. Quantise only at a display boundary
    (`_SQM_DISPLAY_DP`); `sqm_to_bortle`/`sqm_to_zone` take the full-precision value,
    since their thresholds are themselves fixed-decimal.
    """
    return 21.7 - 2.5 * math.log10(radiance_nw + 0.6)


def luminance_to_sqm(la_mcd_m2: float) -> float:
    """
    Falchi physical model (mcd/m² artificial luminance → mag/arcsec²).
        SQM = 22.08 − 2.5 × log10((La + 0.252) / 0.252)
    0.252 mcd/m² is the Falchi (2016) natural sky reference.
    At La = 0: SQM = 22.08; at La = 0.252: SQM ≈ 21.3 (Bortle 3).

    Returns the unrounded model value, matching `radiance_to_sqm`. Both branches are
    now full precision — the La <= 0 branch always was, so the two exits agree.
    """
    if la_mcd_m2 <= 0.0:
        return _SQM_NATURAL
    return _SQM_NATURAL - 2.5 * math.log10(
        (la_mcd_m2 + _L_NATURAL) / _L_NATURAL)


def sqm_to_bortle(sqm: float) -> tuple[int, str]:
    """Return (class_number, description) for a given SQM value."""
    for threshold, cls, desc in _BORTLE:
        if sqm >= threshold:
            return cls, desc
    return 9, "Inner city sky"


def sqm_to_zone(sqm: float) -> str:
    """Return the djlorenz light pollution zone label (e.g. '0', '1a', '3b')."""
    if sqm > 21.99:
        return "0"
    for min_sqm, label in _LORENZ_ZONES:
        if sqm >= min_sqm:
            return label
    return "7b"


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

# In-process cache: Bortle data is static (raster pixels don't change).
# Keyed by (lat, lon) rounded to 2 decimal places (~1 km resolution).
_bortle_mem_cache: dict[tuple, dict | None] = {}


def lookup(lat: float, lon: float) -> dict | None:
    """
    Return light pollution info for a location, using the best available
    source:

      1. VIIRS 2025  — used if radiance > 0 (measurable signal)
      2. Falchi 2016 — fallback for dark sites where VIIRS = 0

    Return dict keys:
      sqm            float | None  — quantised to _SQM_DISPLAY_DP for presentation
      bortle_class   int | None
      bortle_desc    str | None
      lp_zone        str | None  — djlorenz zone ("0", "1a" … "7b")
      below_detection bool  — True only if both sources return 0/None
      source         str   — "VIIRS 2025" or "Falchi 2016"
      sqm_raw        float — the unrounded SQM the classification was derived from

    `bortle_class` and `lp_zone` are derived from the unrounded SQM, matching the
    vectorized classifier in `_extract_dark_sky_candidates`. `sqm` carries the display
    quantum, so at a threshold it can read as the adjacent class; the class is
    authoritative.

    `sqm_raw` is carried so a cached entry can be reclassified exactly without a raster
    read. The cache key quantises the coordinate to 0.01°, coarser than either raster
    pixel (VIIRS 0.00417°, Falchi 0.00833°), so the key cannot identify the pixel an
    entry was read from; storing the reading itself sidesteps that. The sampled
    coordinate is deliberately not stored — entries are shared across every caller
    whose coordinate falls in the same cell.

    Returns None if the raster grids are unavailable or both reads fail.
    """
    _cache_key = (round(lat, 2), round(lon, 2))
    if _cache_key in _bortle_mem_cache:
        return _bortle_mem_cache[_cache_key]

    # DynamoDB cache: light pollution is static, so no TTL.
    # Warm containers hit _bortle_mem_cache above; this layer covers cold containers
    # that haven't seen this location yet, eliminating the S3 reads entirely.
    _db_key = f"bortle|{_cache_key[0]:.2f}|{_cache_key[1]:.2f}"
    _db_result = cache.get(_db_key)
    if _db_result is not None:
        _bortle_mem_cache[_cache_key] = _db_result
        return _db_result

    # S3 fetch (parallel VIIRS + Falchi).
    with ThreadPoolExecutor(max_workers=2) as _pool:
        _viirs_f  = _pool.submit(_viirs_radiance,  lat, lon)
        _falchi_f = _pool.submit(_falchi_luminance, lat, lon)
        radiance  = _viirs_f.result()
        luminance = _falchi_f.result()

    if radiance is not None and radiance > 0:
        # VIIRS has a measurable signal — Falchi result already available but not needed.
        sqm = radiance_to_sqm(radiance)
        bortle_cls, bortle_d = sqm_to_bortle(sqm)
        log.debug("Using VIIRS 2025: radiance=%.3f  SQM=%.3f  Bortle=%d",
                  radiance, sqm, bortle_cls)
        result = {
            "sqm":            round(sqm, _SQM_DISPLAY_DP),
            "bortle_class":   bortle_cls,
            "bortle_desc":    bortle_d,
            "lp_zone":        sqm_to_zone(sqm),
            "below_detection": False,
            "source":         "VIIRS 2025",
            "sqm_raw":        sqm,
        }
        _bortle_mem_cache[_cache_key] = result
        try:
            cache.set(_db_key, result)
        except Exception as _e:
            log.debug("bortle cache write failed: %s", _e)
        return result

    if radiance is None:
        log.debug("VIIRS unavailable, falling back to Falchi")
    else:
        log.debug("VIIRS below detection floor, falling back to Falchi")

    if luminance is None:
        return None   # both sources failed — don't cache (may be a transient error)

    # luminance == 0.0 means below the sensor detection floor (natural sky),
    # not missing data. luminance_to_sqm handles 0.0 → _SQM_NATURAL correctly.
    scaled = luminance * _FALCHI_SCALE
    sqm = luminance_to_sqm(scaled)
    bortle_cls, bortle_d = sqm_to_bortle(sqm)
    log.debug("Using Falchi 2016: luminance=%.4f  scaled=%.4f  SQM=%.3f  Bortle=%d",
              luminance, scaled, sqm, bortle_cls)
    result = {
        "sqm":            round(sqm, _SQM_DISPLAY_DP),
        "bortle_class":   bortle_cls,
        "bortle_desc":    bortle_d,
        "lp_zone":        sqm_to_zone(sqm),
        "below_detection": False,
        "source":         "Falchi 2016",
        "sqm_raw":        sqm,
    }
    _bortle_mem_cache[_cache_key] = result
    try:
        cache.set(_db_key, result)
    except Exception as _e:
        log.debug("bortle cache write failed: %s", _e)
    return result



# ---------------------------------------------------------------------------
# Nearby dark-sky search
# ---------------------------------------------------------------------------

_DIRS_16 = [
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
]

_MAX_SEARCH_RADIUS  = 150   # beyond this the Overpass query grows unreliable and driving isn't practical

# Tier-3 (Nominatim) spatial pre-dedup radius. A dark candidate within this many
# miles of an already-named result is skipped without a network probe, because
# adjacent dark pixels reverse-geocode to the same settlement. Matches the
# long-standing _cluster_points default so it never collapses sites further apart
# than the clustering stage already treats as distinct.
_NAME_DEDUP_MILES = 8.0

# Main public Overpass instance. The overpass.private.coffee mirror was tried but
# is unreachable (connections hang to timeout); other community mirrors
# (kumi.systems, openstreetmap.ru, mail.ru) also failed to respond, while
# overpass-api.de answers the areas-in-radius query reliably (~7-8 s). Respect its
# usage policy via the self-throttle below.
_OVERPASS_URL    = "https://overpass-api.de/api/interpreter"
_NOMINATIM_URL   = "https://nominatim.openstreetmap.org/reverse"
_OVER_WATER      = "__water__"   # sentinel: Nominatim found no state/county — ocean or large water body
_GEO_CACHE_TTL   = 90 * 24 * 3600   # 90 days
_DRIVE_NO_ROUTE  = -1            # sentinel: route matrix returned no duration for this leg
# Drive times use historical traffic (no DepartNow): cached results must be
# time-consistent regardless of when they were computed.
_DRIVE_CACHE_TTL = 86_400        # 24 hours
# GeoRoutes silently snaps an unreachable destination (e.g. an island lighthouse with no
# road) to the nearest road and reports a normal-looking route to THAT point instead —
# no Ferry leg, no notice, no error. A gap this large between the requested destination
# and the route's actual arrival means the last stretch isn't really drivable.
_TAIL_GAP_MILES  = 1.0 / 1.60934   # 1 km

# PAD-US H3 spatial index — module-level lazy-load cache
_PADUS_H3_FILENAME = "darkhours_padus_h3.npz"
_PADUS_UNAVAILABLE = object()   # singleton: tried to load, file missing or unreadable
_padus_h3_cache: "dict | object | None" = None  # None = not yet attempted

# Routable OSM POI index — module-level lazy-load cache (mirrors the PAD-US loader).
# Built by scripts/osm_poi_builder.py; lets find_nearby surface reachable, pre-named POIs
# instead of raw wilderness pixels. See docs/OSM_POI_INDEX.md.
_POI_H3_FILENAME = "osm_pois.npz"
_POI_UNAVAILABLE = object()     # singleton: tried to load, file missing or unreadable
_poi_h3_cache: "object | None" = None  # None = not yet attempted

# Lake mask — module-level lazy-load cache, same pattern as the indexes above.
# Built by scripts/build_lake_mask.py. See docs/LAKE_MASK.md.
_LAKE_MASK_FILENAME = "lake_mask.npz"
_LAKE_MASK_UNAVAILABLE = object()   # singleton: tried to load, file missing or unreadable
_lake_mask_cache: "object | None" = None  # None = not yet attempted

# poi_type code = index into this tuple (must match scripts/osm_poi_builder.POI_TYPE_LABELS).
_POI_TYPE_LABELS = (
    "parking", "viewpoint", "camp_site", "rest_area",
    "caravan_site", "picnic_site", "ranger_station", "observatory", "attraction",
    "information", "tourism", "pier", "lighthouse", "tower",
    "summer_camp", "firepit", "beach_resort", "historic",
)

# POI types that are somewhere to set up. The rest (signs, plaques, historic sites, wineries and
# other attractions) are sights: find_nearby returns them only when there is no spot.
_SPOT_TYPES = frozenset({
    "parking", "viewpoint", "camp_site", "rest_area", "caravan_site", "picnic_site",
    "observatory", "pier", "lighthouse", "tower",
})
# When no spot in a US search is dark enough, spots up to this class are offered instead.
_FALLBACK_POI_BORTLE = 4

# "City, ST" suffixes that mean the reverse-geocoded point is in the US. Puerto Rico is left
# out because the POI index has no places there.
_US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
    "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())

_AREA_PRIORITY = {
    "wilderness":      0,
    "national_park":   1,
    "protected_area":  2,
    "national_forest": 3,
    "nature_reserve":  4,
    "forest":          5,
}


# Reverse-geocode fan-out width for backends with no per-second policy (AWS Location).
# Each find_nearby on the aws backend issues at most this many concurrent geocode
# calls; keep it modest so aggregate TPS across concurrent worker Lambdas stays under
# the SearchPlaceIndexForPosition service quota (default ~50 req/s, raisable).
_GEOCODE_MAX_WORKERS = int(os.environ.get("PYNIGHTSKY_GEOCODE_WORKERS", "8"))

# Shared boto3 'location' client (built once per process, reused across calls and
# threads). Rebuilding it per call reloads the service model and discards the HTTP
# connection pool — paying a fresh TLS handshake every request. botocore low-level
# clients are thread-safe for calls, so a single pooled client backs the parallel
# reverse-geocode fan-out. Double-checked locking guards the one-time construction.
_location_client = None
_location_client_lock = threading.Lock()
_georoutes_client = None
_georoutes_client_lock = threading.Lock()


def _location():
    """Return the process-wide AWS Location client, building it lazily once."""
    global _location_client
    if _location_client is None:
        with _location_client_lock:
            if _location_client is None:
                import boto3
                from botocore.config import Config
                region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
                _location_client = boto3.client(
                    "location",
                    region_name=region,
                    # Pool ≥ fan-out width so parallel calls don't queue on connections;
                    # adaptive retries absorb ThrottlingException near the TPS quota.
                    # Timeouts + attempt count are bounded so a real outage surfaces
                    # to the circuit breaker in ~15s, not minutes — the breaker's
                    # time-to-trip is threshold × worst-case call latency.
                    config=Config(
                        max_pool_connections=max(_GEOCODE_MAX_WORKERS + 2, 10),
                        connect_timeout=2.0,
                        read_timeout=5.0,
                        retries={"total_max_attempts": 2, "mode": "adaptive"},
                    ),
                )
    return _location_client


def _georoutes():
    """Return the process-wide Amazon Location GeoRoutes client (point-to-point drive times).

    GeoRoutes is the modern, resource-less routing API (no route calculator to create).
    `_aws_drive_times` fans out one CalculateRoutes call per leg concurrently
    (bounded by `_GEOCODE_MAX_WORKERS`), so the pool is sized like `_location()`'s to
    avoid connection queueing. Separate from the legacy `location` client (still used
    for place-index reverse-geocoding)."""
    global _georoutes_client
    if _georoutes_client is None:
        with _georoutes_client_lock:
            if _georoutes_client is None:
                import boto3
                from botocore.config import Config
                region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
                _georoutes_client = boto3.client(
                    "geo-routes",
                    region_name=region,
                    # Same latency bounds as _location() — see the comment there.
                    config=Config(
                        max_pool_connections=max(_GEOCODE_MAX_WORKERS + 2, 10),
                        connect_timeout=2.0,
                        read_timeout=5.0,
                        retries={"total_max_attempts": 2, "mode": "adaptive"},
                    ),
                )
    return _georoutes_client


def _reset_location_client() -> None:
    """Drop the cached AWS clients (used by tests, mirrors ports.reset_backend)."""
    global _location_client, _georoutes_client
    _location_client = None
    _georoutes_client = None


def _drive_cache_key(olat: float, olon: float, dlat: float, dlon: float) -> str:
    """Per-leg drive-time cache key (origin→destination, rounded to ~111 m)."""
    return f"route_drive|{olat:.3f}|{olon:.3f}|{dlat:.3f}|{dlon:.3f}"


def _aws_route_one(client, origin_lat: float, origin_lon: float,
                    dest_lat: float, dest_lon: float) -> tuple:
    """Single point-to-point GeoRoutes CalculateRoutes call →
    (minutes, miles, warnings, tail_miles).

    Deliberately NOT CalculateRouteMatrix. Two independent problems with that endpoint,
    both confirmed with live calls (authenticated AWS CLI session) against the exact Juneau, AK
    coordinates that surfaced this bug:
    1. RouteMatrixEntry is just {Distance, Duration, Error} — no Notices, no Legs — so a
       ferry/dirt-road violation can't be read off it structurally.
    2. Bigger in practice: passing `Avoid` with TravelMode=Car imposes an undocumented
       60 km cap between origin and EACH destination — exceeding it raises a
       ValidationException for the WHOLE batched request (not just that one leg). At this
       app's 60-120mi search radii that's routine, so PR #107's Avoid={Ferries,DirtRoads}
       addition silently broke drive-time computation for every candidate in most
       searches, not just ferry detection (caught by the blanket except/log.debug in
       _aws_drive_times). CalculateRoutes has no such cap.

    Detection: a ferry crossing is a structural Legs[].Type == "Ferry"; there IS also a
    real "ViolatedAvoidFerry" notice, but nested under Legs[].FerryLegDetails.Notices[].Code
    (a different shape than the one below) — checking the leg Type directly is simpler and
    doesn't depend on notice ordering. Dirt-road usage is
    Legs[].VehicleLegDetails.Notices[].Code == "ViolatedAvoidDirtRoad".

    A third failure mode (confirmed live, Sand Island Lighthouse WI — an island reachable
    only by boat): GeoRoutes can't route to a destination with no nearby road, so instead
    of erroring it silently snaps the arrival to the nearest reachable road and reports a
    normal-looking Duration/Distance for THAT point — no Ferry leg, no notice at all.
    Detected by comparing the final leg's actual arrival position against the requested
    destination; a gap over _TAIL_GAP_MILES means the last stretch wasn't really driven,
    surfaced as tail_miles rather than collapsing the whole route to "no route" — the
    drivable portion up to that point is still real and worth showing.

    A ferry leg is one AWS could not avoid (Avoid=Ferries prefers any land route), so the
    route is kept with a "Car ferry" warning: the place is on an island a car ferry serves.

    Returns (None, None, [], None) for a route that's absent, or on any API error — the
    caller decides whether an exception here should be cached (it re-raises those).
    """
    resp = client.calculate_routes(
        Origin=[origin_lon, origin_lat],
        Destination=[dest_lon, dest_lat],
        TravelMode="Car",
        Avoid={"Ferries": True, "DirtRoads": True},
    )
    routes = resp.get("Routes") or []
    if not routes:
        return None, None, [], None
    legs = routes[0].get("Legs", [])
    warnings = []
    if any(leg.get("Type") == "Ferry" for leg in legs):
        warnings.append("Car ferry")
    for leg in legs:
        codes = [n.get("Code") for n in (leg.get("VehicleLegDetails") or {}).get("Notices", [])]
        if "ViolatedAvoidDirtRoad" in codes:
            warnings.append("Dirt roads")
            break

    tail_miles = None
    if legs:
        arrival = (legs[-1].get("VehicleLegDetails") or {}).get("Arrival") or {}
        pos = (arrival.get("Place") or {}).get("Position")   # [lon, lat]
        if pos:
            gap_miles = _haversine_miles(dest_lat, dest_lon, pos[1], pos[0])
            if gap_miles > _TAIL_GAP_MILES:
                tail_miles = round(gap_miles, 1)

    summary = routes[0].get("Summary") or {}
    secs, meters = summary.get("Duration"), summary.get("Distance")   # seconds, metres
    if secs is None and legs:
        # A route with a ferry leg has no route Summary: add up each leg's Overview, which
        # for a ferry includes the wait for the boat.
        overviews = [((leg.get(f"{leg.get('Type')}LegDetails") or {}).get("Summary") or {})
                     .get("Overview") or {} for leg in legs]
        if all(o.get("Duration") is not None for o in overviews):
            secs = sum(o["Duration"] for o in overviews)
            meters = sum(o.get("Distance") or 0 for o in overviews)
    mins  = round(secs / 60) if secs is not None else None
    miles = round(meters / 1609.34) if meters is not None else None
    return mins, miles, warnings, tail_miles


def _drive_to(c: dict) -> "tuple[float, float]":
    """Where a route to this result ends: its parking spot, or the place itself."""
    if c.get("park_lat") is not None and c.get("park_lon") is not None:
        return c["park_lat"], c["park_lon"]
    return c["lat"], c["lon"]


def _aws_drive_times(origin_lat: float, origin_lon: float, clusters: list) -> None:
    """Annotate each cluster dict with drive_minutes (int | None) via AWS Location GeoRoutes.

    AWS-backend only. Mutates in-place. Silently sets None on any API failure so the
    caller always has the field, just without a value.

    Routes to the place's parking spot when the index has one (see _drive_to).

    Per-leg cached (origin→destination, rounded): repeat searches within 24 h skip
    the routing call entirely; only cache-missing legs are sent to AWS, in parallel
    (bounded fan-out — see _aws_route_one for why this is point-to-point CalculateRoutes
    rather than the batched CalculateRouteMatrix). Historical traffic (no DepartNow) keeps
    cached ETAs consistent regardless of when they were computed.

    Annotates drive_minutes (int | None), drive_miles (road distance, int | None),
    warnings (list[str]): non-fatal avoidance violations (a car ferry, dirt roads), and
    tail_miles (float | None): set when the route's actual arrival point is more than
    _TAIL_GAP_MILES from where we asked to drive (e.g. an island with no road) — the
    drive_minutes/drive_miles up to that point are still real, but the last tail_miles
    isn't drivable. A route that needs a car ferry keeps its drive time, with a warning.

    Routes ONLY is_poi candidates: raw backcountry fallbacks have no established road
    access, so routing them wastes the API on an unreachable point. They get
    drive_minutes=drive_miles=None (the frontend then hides the drive-time UI).
    """
    if not clusters:
        return
    # 1. Serve cached legs from prior searches; collect the misses. The cached value is
    #    {"m":min,"mi":road_miles,"w":warnings,"t":tail_miles} or the _DRIVE_NO_ROUTE
    #    sentinel ("computed, no route" ≠ miss). Legacy int = minutes only.
    misses = []
    for c in clusters:
        if not c.get("is_poi"):
            c["drive_minutes"] = None      # never route a non-routable fallback pixel
            c["drive_miles"] = None
            c["warnings"] = []
            c["tail_miles"] = None
            continue
        cached = cache.get(_drive_cache_key(origin_lat, origin_lon, *_drive_to(c)))
        if cached is not None:
            if cached == _DRIVE_NO_ROUTE:
                c["drive_minutes"], c["drive_miles"], c["warnings"], c["tail_miles"] = None, None, [], None
            elif isinstance(cached, dict):
                c["drive_minutes"] = cached.get("m")
                c["drive_miles"] = cached.get("mi")
                c["warnings"] = cached.get("w", [])
                c["tail_miles"] = cached.get("t")
            else:                          # legacy int cache entry: minutes only
                c["drive_minutes"], c["drive_miles"], c["warnings"], c["tail_miles"] = cached, None, [], None
        else:
            # until filled below
            c["drive_minutes"], c["drive_miles"], c["warnings"], c["tail_miles"] = None, None, [], None
            misses.append(c)
    if not misses:
        return
    # Circuit breaker: one gate per batch (a granted probe covers the whole
    # bounded fan-out); skipped legs keep the None fields set above, matching
    # the "silently None on API failure" contract.
    if not _cb.allow("aws_georoutes"):
        log.debug("GeoRoutes drive times skipped — circuit open")
        return
    # 2. Parallel GeoRoutes point-to-point calls, one per uncached leg; cache each result.
    #    On a per-leg API error, leave that leg's fields None and DON'T cache it, so a
    #    transient failure isn't sticky — other legs in the same batch are unaffected.
    #    `misses` is already small (candidates capped at _MAX_RESULTS=10, plus
    #    best_available), so fan-out stays bounded regardless of search radius.
    try:
        client = _georoutes()
    except Exception as e:
        log.debug("GeoRoutes client init failed: %s", e)
        return
    workers = min(_GEOCODE_MAX_WORKERS, len(misses))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(_aws_route_one, client, origin_lat, origin_lon,
                              *_drive_to(c)): c for c in misses}
        for fut in futures:
            c = futures[fut]
            try:
                mins, miles, warnings, tail_miles = fut.result()
                _ph.record("aws_georoutes", "ok")
                _cb.on_success("aws_georoutes")
            except Exception as e:
                _ph.record("aws_georoutes", "error", _ph.aws_error_detail(e))
                _cb.on_failure("aws_georoutes")
                log.debug("GeoRoutes calculate_routes failed: %s", e)
                continue
            c["drive_minutes"], c["drive_miles"] = mins, miles
            c["warnings"], c["tail_miles"] = warnings, tail_miles
            cache.set(_drive_cache_key(origin_lat, origin_lon, *_drive_to(c)),
                      {"m": mins, "mi": miles, "w": warnings, "t": tail_miles}
                      if mins is not None else _DRIVE_NO_ROUTE,
                      ttl_seconds=_DRIVE_CACHE_TTL)


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in miles between two lat/lon points."""
    R    = 3958.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a    = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


def _bearing_label(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    """16-point compass bearing from point 1 to point 2."""
    lat1r = math.radians(lat1)
    lat2r = math.radians(lat2)
    dlon  = math.radians(lon2 - lon1)
    x     = math.sin(dlon) * math.cos(lat2r)
    y     = math.cos(lat1r) * math.sin(lat2r) - math.sin(lat1r) * math.cos(lat2r) * math.cos(dlon)
    az    = math.degrees(math.atan2(x, y)) % 360
    return _DIRS_16[round(az / 22.5) % 16]


def _dedup_domes_by_direction(dome_clusters: list) -> list:
    """Keep only the nearest candidate per 16-point compass bucket (``dome["direction"]``).

    Applied before calling ``_settlement()`` to name a candidate, not after — two
    blobs in the same compass direction from the origin almost always resolve to
    the same named place, so naming both wastes a reverse-geocode call. Measured
    13 real search origins (real S3 raster data): a 60.8% cut in dome-naming
    calls (260 -> 102). The final shown-dome set is unchanged: the post-naming
    name-based dedup still runs afterward as a free safety net for the rare
    cross-direction name collision.
    """
    nearest_by_direction: dict[str, dict] = {}
    for dome in dome_clusters:
        rival = nearest_by_direction.get(dome["direction"])
        if rival is None or dome["distance_miles"] < rival["distance_miles"]:
            nearest_by_direction[dome["direction"]] = dome
    return sorted(
        nearest_by_direction.values(), key=lambda p: (-p["bortle_class"], p["distance_miles"])
    )


def _sqm_to_bortle_array(sqm_arr: "np.ndarray") -> "np.ndarray":
    """
    Vectorized sqm_to_bortle over a 2-D array.
    Returns int8 array; 0 where sqm_arr is NaN (ocean / nodata sentinel).
    """
    import numpy as np
    thresholds = np.array([t for t, _, _ in reversed(_BORTLE)], dtype=np.float64)
    classes    = np.array([c for _, c, _ in reversed(_BORTLE)], dtype=np.int8)
    valid = ~np.isnan(sqm_arr)
    out   = np.zeros(sqm_arr.shape, dtype=np.int8)
    idx   = np.searchsorted(thresholds, sqm_arr[valid], side="right") - 1
    out[valid] = classes[np.clip(idx, 0, len(classes) - 1)]
    return out


def _load_raster_window(
    source_key: str,
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    out_shape: "tuple[int, int] | None" = None,
) -> "np.ndarray | None":
    """
    Read a bounding-box sub-window from a named raster source into a float64 ndarray.

    Row 0 = max_lat (north edge); last row = min_lat (south edge).
    Col 0 = min_lon (west edge); last col = max_lon (east edge).
    Nodata and negative pixels are clamped to 0.0.

    out_shape: optional (rows, cols) to resample the window on read — use this to
    align a coarser raster (e.g. Falchi) to the VIIRS pixel grid so both arrays
    are shape-identical before any arithmetic.

    Delegates to the active RasterSource's grid reader (tiled raw-binary; numpy +
    boto3, no GDAL). Both datasets are EPSG:4326 so there is no runtime reproject.
    Returns None on any error (backend unavailable, read failure).
    """
    try:
        return ports.get_backend().raster_source.read_window(
            source_key, min_lat, max_lat, min_lon, max_lon, out_shape=out_shape,
        )
    except Exception as exc:
        log.warning("_load_raster_window(%r, %.3f, %.3f, %.3f, %.3f) failed: %s",
                    source_key, min_lat, max_lat, min_lon, max_lon, exc)
        return None


def _resample_to_shape(arr: "np.ndarray", target_shape: "tuple[int, int]") -> "np.ndarray":
    """Nearest-neighbour upscale *arr* to *target_shape* using integer strides.

    Equivalent to passing out_shape to read_window() but applied post-read so both
    rasters can be fetched in parallel before alignment.  Falchi is always coarser
    than VIIRS, so we only need to handle the upscaling direction.
    """
    import numpy as np
    src_rows, src_cols = arr.shape
    tgt_rows, tgt_cols = target_shape
    row_idx = np.round(np.linspace(0, src_rows - 1, tgt_rows)).astype(np.intp)
    col_idx = np.round(np.linspace(0, src_cols - 1, tgt_cols)).astype(np.intp)
    return arr[np.ix_(row_idx, col_idx)]


def _connected_components_8(mask: "np.ndarray") -> "tuple[np.ndarray, int]":
    """Label 8-connected components of a 2-D boolean ``mask``.

    Pure-numpy drop-in for ``scipy.ndimage.label(mask, structure=np.ones((3, 3)))``:
    returns ``(labeled, n_features)`` with background = 0 and components numbered
    1..n in raster-scan order of first appearance — byte-identical to scipy's output
    (verified over random masks), so scipy is not a runtime dependency.

    Vectorised union-find by min-label propagation: build the 8-connectivity edges
    (4 shift directions cover all neighbour pairs), then iteratively push the minimum
    flat index across each edge with pointer-jumping until stable. Each component's
    representative is its minimum flat index, so sorting the unique representatives
    reproduces scipy's first-appearance numbering.
    """
    import numpy as np

    rows, cols = mask.shape
    n = rows * cols
    labeled = np.zeros((rows, cols), dtype=np.int64)
    if n == 0 or not mask.any():
        return labeled, 0

    grid = np.arange(n).reshape(rows, cols)
    a_parts, b_parts = [], []

    def _add(sel, ga, gb):
        if sel.any():
            a_parts.append(ga[sel])
            b_parts.append(gb[sel])

    _add(mask[:, :-1] & mask[:, 1:],   grid[:, :-1],  grid[:, 1:])    # right
    _add(mask[:-1, :] & mask[1:, :],   grid[:-1, :],  grid[1:, :])    # down
    _add(mask[:-1, :-1] & mask[1:, 1:], grid[:-1, :-1], grid[1:, 1:])  # down-right
    _add(mask[:-1, 1:] & mask[1:, :-1], grid[:-1, 1:],  grid[1:, :-1])  # down-left

    labels = np.arange(n)
    if a_parts:
        a = np.concatenate(a_parts)
        b = np.concatenate(b_parts)
        while True:
            prev = labels
            cand = np.minimum(labels[a], labels[b])
            nxt = labels.copy()
            np.minimum.at(nxt, a, cand)
            np.minimum.at(nxt, b, cand)
            nxt = nxt[nxt]                        # pointer-jump for fast convergence
            if np.array_equal(nxt, prev):
                break
            labels = nxt

    fg = mask.ravel()
    reps = labels[fg]
    uniq = np.unique(reps)                        # ascending = first-appearance order
    remap = np.zeros(n, dtype=np.int64)
    remap[uniq] = np.arange(1, uniq.size + 1)
    out = np.zeros(n, dtype=np.int64)
    out[fg] = remap[reps]
    return out.reshape(rows, cols), int(uniq.size)


def _window_pixel_grid(
    dataset: str,
    min_lat: float, max_lat: float, min_lon: float, max_lon: float,
    rows: int, cols: int,
) -> "tuple[np.ndarray, np.ndarray]":
    """Pixel-center (lat_grid, lon_grid) for a raster window, anchored to
    *dataset*'s fixed absolute grid origin rather than this window's own bounds.

    ``row0``/``col0`` mirror ``gridraster.GridArray.read_window``'s computation
    exactly, so a label built here for a given pixel matches the label any other
    window would build for that same physical pixel — regardless of where each
    window's bounds happen to fall. Building labels from each window's own
    ``np.linspace(max_lat, min_lat, rows)`` (the previous approach) let two
    windows covering the same real-world pixel disagree by up to ~1.5 miles,
    which fed directly into the reverse-geocode cache key and silently doubled
    (or worse) live lookups for the same real-world place.
    """
    import numpy as np
    west, north, x_res, y_res = ports.get_backend().raster_source.grid_meta(dataset)
    col0 = round((min_lon - west) / x_res)
    row0 = round((north - max_lat) / y_res)
    lat_vals = north - (row0 + np.arange(rows) + 0.5) * y_res
    lon_vals = west + (col0 + np.arange(cols) + 0.5) * x_res
    return np.meshgrid(lat_vals, lon_vals, indexing="ij")


def _find_light_domes_from_array(
    viirs_array: "np.ndarray",
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    tier_min_bortle: int = 8,
    min_blob_pixels: int = 4,
    lat_grid: "np.ndarray | None" = None,
    lon_grid: "np.ndarray | None" = None,
    land_mask: "np.ndarray | None" = None,
    viirs_sqm_arr: "np.ndarray | None" = None,
) -> list:
    """
    Pure numpy function — no I/O, no scipy, testable with synthetic arrays.

    Identifies contiguous regions of pixels whose Bortle class is >= tier_min_bortle
    and returns each blob's radiance-weighted centroid and peak Bortle class.

    Parameters
    ----------
    viirs_array : ndarray, shape (rows, cols), float64
        VIIRS radiance in nW/cm²/sr, non-negative (nodata clamped to 0).
        Row 0 = max_lat (north); last row = min_lat (south).
        Col 0 = min_lon (west); last col = max_lon (east).
    min_lat, max_lat, min_lon, max_lon : float
        Bounding box of the array in WGS-84 degrees.
    tier_min_bortle : int
        Minimum Bortle class to enter the tier mask (default 8 = city sky).
    min_blob_pixels : int
        Blobs smaller than this are discarded as noise (default 4).

    Returns
    -------
    list of (lat: float, lon: float, max_bortle: int) tuples.
    Returns [] if the array is empty or no blobs qualify.
    """
    import numpy as np

    rows, cols = viirs_array.shape
    if rows == 0 or cols == 0:
        return []

    # ── Coordinate grids ──────────────────────────────────────────────────────
    # indexing="ij" ensures lat_grid[r, c] and lon_grid[r, c] correspond to the
    # same pixel (r, c) in viirs_array.  Default "xy" would transpose lat/lon.
    # This window-relative fallback is for standalone/test callers only (this
    # function stays pure numpy, no backend I/O) — find_nearby always supplies
    # lat_grid/lon_grid pre-built by _window_pixel_grid, anchored to the raster's
    # fixed absolute grid so the same real-world pixel labels identically no
    # matter which window it was read through.
    if lat_grid is None:
        lat_vals = np.linspace(max_lat, min_lat, rows)   # row 0 = north = max_lat
        lon_vals = np.linspace(min_lon, max_lon, cols)   # col 0 = west  = min_lon
        lat_grid, lon_grid = np.meshgrid(lat_vals, lon_vals, indexing="ij")

    # ── SQM + Bortle arrays ───────────────────────────────────────────────────
    # Do not round — rounding before thresholding causes systematic Bortle
    # misclassification near SQM boundaries.
    #
    # If the caller pre-computed viirs_sqm_arr (no ocean mask yet), apply the
    # ocean mask to the SQM array directly — equivalent to masking radiance
    # first and then computing SQM (NaN stays NaN through the log10 formula).
    # Otherwise fall back to the original radiance-copy path.
    if viirs_sqm_arr is not None:
        if land_mask is not None:
            sqm_arr = np.where(land_mask, viirs_sqm_arr, np.nan)
        else:
            sqm_arr = viirs_sqm_arr
    else:
        arr = viirs_array.copy()
        if _HAS_GLM:
            if land_mask is not None:
                arr = np.where(land_mask, arr, np.nan)
            else:
                _mod = _land_mask_mod()
                if _mod is not None:
                    arr = np.where(_mod.is_land(lat_grid, lon_grid), arr, np.nan)
        sqm_arr = np.where(arr > 0, 21.7 - 2.5 * np.log10(arr + 0.6), np.nan)
    bortle_arr = _sqm_to_bortle_array(sqm_arr)

    # ── Tier mask ─────────────────────────────────────────────────────────────
    tier_mask = (bortle_arr >= tier_min_bortle) & (bortle_arr != 0)
    if not tier_mask.any():
        return []

    # ── Connected-component labeling (8-connectivity) ─────────────────────────
    # 8-connectivity merges diagonally adjacent pixels, matching how city skyglow
    # blobs appear in the raster (not strictly axis-aligned). _connected_components_8
    # is a pure-numpy drop-in for scipy.ndimage.label (same partition AND label
    # numbering), so scipy is no longer a runtime dependency.
    labeled, n_features = _connected_components_8(tier_mask)

    # ── Per-blob reductions (radiance-weighted centroid + peak Bortle, vectorised) ─
    # viirs_array (not tier_mask) is the centroid weighting array so the centroid
    # gravitates toward the brightest core rather than the geometric centre — for a
    # crescent metro the geometric centroid can land in a bay or dark suburb.
    # Every label is reduced in a few full-array bincount/maximum.at passes (no
    # per-blob Python loop, no scipy index= APIs); output is identical.
    sizes = np.bincount(labeled.ravel())          # pixel count per label (index 0 = bg)
    keep = np.nonzero(sizes >= min_blob_pixels)[0]
    keep = keep[keep != 0]
    if keep.size == 0:
        return []

    n_lab   = sizes.size                          # n_features + 1 (incl. background)
    lab_flat = labeled.ravel()
    weights  = viirs_array.ravel().astype(np.float64)
    row_idx  = np.repeat(np.arange(rows, dtype=np.float64), cols)
    col_idx  = np.tile(np.arange(cols, dtype=np.float64), rows)
    # Radiance-weighted centroid: sum(w*coord)/sum(w) per label (matches
    # scipy.ndimage.center_of_mass(viirs_array, labeled)); zero total weight → NaN.
    wsum = np.bincount(lab_flat, weights=weights,           minlength=n_lab)
    rsum = np.bincount(lab_flat, weights=weights * row_idx, minlength=n_lab)
    csum = np.bincount(lab_flat, weights=weights * col_idx, minlength=n_lab)
    with np.errstate(invalid="ignore", divide="ignore"):
        cen_row = rsum[keep] / wsum[keep]
        cen_col = csum[keep] / wsum[keep]
    # Peak Bortle per label (matches scipy.ndimage.maximum(bortle_arr, labeled)).
    maxb = np.zeros(n_lab, dtype=np.int64)
    np.maximum.at(maxb, lab_flat, bortle_arr.ravel().astype(np.int64))
    max_bortle = maxb[keep]

    results = []
    for row_f, col_f, mb in zip(cen_row, cen_col, max_bortle):
        # A degenerate blob (zero total weight) yields a NaN centroid — skip it.
        if math.isnan(row_f) or math.isnan(col_f):
            continue
        row_i = min(int(round(row_f)), rows - 1)
        col_i = min(int(round(col_f)), cols - 1)
        results.append((
            float(lat_grid[row_i, col_i]),
            float(lon_grid[row_i, col_i]),
            int(mb),
        ))

    return results


def _extract_dark_sky_candidates(
    viirs_array: "np.ndarray",
    falchi_array: "np.ndarray | None",
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    origin_lat: float,
    origin_lon: float,
    radius_miles: float,
    dark_threshold: int,
    poi_index: "_PoiIndex | None" = None,
    lat_grid: "np.ndarray | None" = None,
    lon_grid: "np.ndarray | None" = None,
    land_mask: "np.ndarray | None" = None,
    viirs_sqm_arr: "np.ndarray | None" = None,
    raw_fallback: bool = True,
) -> list:
    """
    Pure numpy function — no I/O (the caller loads poi_index), no scipy dependency.

    Builds a composite Bortle array (VIIRS primary, Falchi fills VIIRS-zero pixels),
    applies a vectorised haversine radius mask, and returns candidate dicts
    compatible with the existing _cluster_points() input format.

    POI-first reachability: when poi_index is given, the dark mask is intersected with
    the routable OSM POI index; if any POI falls on a dark pixel, ONLY those POIs are
    returned (is_poi=True, pre-named, routable). Raw backcountry pixels (is_poi=False)
    are the fallback, returned only when no POI intersects and raw_fallback is True.

    Pre-sorts by distance and caps at _MAX_ARRAY_EXTRACT candidates before
    materialising any Python objects, bounding _cluster_points to at most
    _MAX_ARRAY_EXTRACT² haversine calls.

    Returns [] if viirs_array is None or has zero pixels.
    """
    import numpy as np

    if viirs_array is None:
        return []
    rows, cols = viirs_array.shape
    if rows == 0 or cols == 0:
        return []

    # ── Coordinate grids ──────────────────────────────────────────────────────
    # Standalone/test fallback only — see the matching comment in
    # _find_light_domes_from_array; find_nearby always passes pre-built grids.
    if lat_grid is None:
        lat_vals = np.linspace(max_lat, min_lat, rows)
        lon_vals = np.linspace(min_lon, max_lon, cols)
        lat_grid, lon_grid = np.meshgrid(lat_vals, lon_vals, indexing="ij")

    # ── Land mask (compute once, reused in dark_mask below) ───────────────────
    if land_mask is None and _HAS_GLM:
        _mod = _land_mask_mod()
        if _mod is not None:
            land_mask = _mod.is_land(lat_grid, lon_grid)

    # ── Composite Bortle array ────────────────────────────────────────────────
    # VIIRS primary: any pixel with measurable radiance.
    # Reuse pre-computed SQM when the caller provides it (saves one log10 pass).
    if viirs_sqm_arr is not None:
        sqm_viirs = viirs_sqm_arr
    else:
        sqm_viirs = np.where(
            viirs_array > 0,
            21.7 - 2.5 * np.log10(viirs_array + 0.6),
            np.nan,
        )
    bortle_arr = _sqm_to_bortle_array(sqm_viirs)

    # Falchi fills VIIRS-zero pixels (dark sites below VIIRS detection floor)
    if falchi_array is not None:
        viirs_zero  = viirs_array == 0
        falchi_scaled = falchi_array * _FALCHI_SCALE
        sqm_falchi = np.where(
            falchi_scaled > 0,
            _SQM_NATURAL - 2.5 * np.log10(
                (falchi_scaled + _L_NATURAL) / _L_NATURAL
            ),
            np.nan,
        )
        falchi_bortle = _sqm_to_bortle_array(sqm_falchi)
        # VIIRS-zero AND Falchi-zero → pristine sky (Bortle 1)
        falchi_bortle = np.where(
            np.isnan(sqm_falchi) & viirs_zero, 1, falchi_bortle
        )
        bortle_arr = np.where(
            viirs_zero & (bortle_arr == 0), falchi_bortle, bortle_arr
        )

    # Combined SQM array: mirrors bortle_arr source selection.
    # VIIRS-measured pixels use sqm_viirs; Falchi-filled pixels use sqm_falchi;
    # pristine sky pixels (both sources zero) have NaN → stored as None.
    if falchi_array is not None:
        sqm_arr = np.where(viirs_array > 0, sqm_viirs, sqm_falchi)
    else:
        sqm_arr = sqm_viirs

    # ── Vectorised haversine distance ─────────────────────────────────────────
    dlat = np.radians(lat_grid - origin_lat)
    dlon = np.radians(lon_grid - origin_lon)
    a = (
        np.sin(dlat / 2) ** 2
        + np.cos(np.radians(origin_lat)) * np.cos(np.radians(lat_grid))
        * np.sin(dlon / 2) ** 2
    )
    dist_array = 2 * 3958.8 * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))
    radius_mask = dist_array <= radius_miles

    # ── Dark pixel mask ───────────────────────────────────────────────────────
    # IMPORTANT: do NOT check ~np.isnan(viirs_array) here — viirs_array is raw
    # unmutated input, so it never contains NaN.  The Falchi fallback above also
    # assigns bortle_class=1 to ocean VIIRS-zero pixels, so bortle_arr > 0 alone
    # is insufficient.  _glm.is_land() is the authoritative ocean exclusion.
    dark_mask = (bortle_arr > 0) & (bortle_arr <= dark_threshold) & radius_mask
    if land_mask is not None:
        dark_mask &= land_mask

    candidate_rows, candidate_cols = np.where(dark_mask)
    if candidate_rows.size == 0:
        return []

    # ── POI-first reachability ────────────────────────────────────────────────
    # If the caller supplied the routable OSM POI index, intersect it with the dark
    # mask. When any POI sits on a dark pixel, surface ONLY POIs (already named +
    # routable); raw backcountry pixels below are the fallback for POI-less dark areas.
    if poi_index is not None:
        poi_candidates = _extract_poi_candidates(
            poi_index, dark_mask, bortle_arr, sqm_arr,
            min_lat, max_lat, min_lon, max_lon, origin_lat, origin_lon,
            lat_grid=lat_grid, lon_grid=lon_grid,
        )
        if poi_candidates:
            return poi_candidates
    if not raw_fallback:
        return []

    # ── Lakes ─────────────────────────────────────────────────────────────────
    # _glm.is_land() is ocean-only: it calls the Great Lakes land. Applied to raw pixels
    # only. POIs are cleared of open-water entries when their index is built, because a
    # mapped campground or pier on a small island can sit in a lake cell.
    lake_mask = _load_lake_mask()
    if lake_mask is not None:
        on_shore = ~lake_mask.contains(
            lat_grid[candidate_rows, candidate_cols], lon_grid[candidate_rows, candidate_cols])
        candidate_rows, candidate_cols = candidate_rows[on_shore], candidate_cols[on_shore]
        if candidate_rows.size == 0:
            return []

    # ── Pre-sort by distance and cap ─────────────────────────────────────────
    # _cluster_points is O(N²) in haversine calls; a rural 150-mile search can
    # yield 250 000+ dark pixels.  Sorting and slicing here keeps _cluster_points
    # bounded at _MAX_ARRAY_EXTRACT² calls regardless of search area darkness.
    _MAX_ARRAY_EXTRACT = 500
    _N_BANDS           = 6          # distance bands across the search radius
    _PER_BAND          = (_MAX_ARRAY_EXTRACT + _N_BANDS - 1) // _N_BANDS  # ≈83

    valid_distances = dist_array[candidate_rows, candidate_cols]
    valid_bortles   = bortle_arr[candidate_rows, candidate_cols]

    # Stratified sampling: take up to _PER_BAND candidates per distance band,
    # darkest-first within each band.  Without this, when an entire search radius
    # is Bortle 1 the nearest-first cap fills all 500 slots with pixels from the
    # first 20 miles, and sites 80+ miles away (Grand Canyon, etc.) never appear.
    band_width = radius_miles / _N_BANDS
    selected: list[np.ndarray] = []
    for band in range(_N_BANDS):
        lo, hi = band * band_width, (band + 1) * band_width
        in_band = np.where((valid_distances >= lo) & (valid_distances < hi))[0]
        if in_band.size == 0:
            continue
        band_key = valid_bortles[in_band] * 1e6 + valid_distances[in_band]
        best = in_band[np.argsort(band_key)[:_PER_BAND]]
        selected.append(best)

    sorted_idx = np.concatenate(selected) if selected else np.array([], dtype=int)
    best_rows   = candidate_rows[sorted_idx]
    best_cols   = candidate_cols[sorted_idx]

    candidates = []
    for r, c in zip(best_rows, best_cols):
        _sqm = float(sqm_arr[r, c])
        candidates.append({
            "lat":            float(lat_grid[r, c]),
            "lon":            float(lon_grid[r, c]),
            "bortle_class":   int(bortle_arr[r, c]),
            "sqm":            None if np.isnan(_sqm) else _sqm,
            "distance_miles": round(float(dist_array[r, c]), 1),
            "direction":      _bearing_label(
                                  origin_lat, origin_lon,
                                  float(lat_grid[r, c]), float(lon_grid[r, c])),
            "name":           None,
            "is_poi":         False,   # raw backcountry pixel: not a routable POI
            "poi_type":       None,
        })
    return candidates


def _cluster_points(points: list, merge_miles: float = 8.0) -> list:
    """
    Greedy de-duplication: drop points within merge_miles of a darker/nearer one.
    Input points must have 'lat', 'lon', 'bortle_class', 'distance_miles'.
    Returns a reduced list of cluster representatives.

    Uses a vectorised numpy distance matrix (O(N²) numpy broadcast) instead of a
    Python double loop, cutting clustering time ~15× for the 500-candidate cap.
    """
    import numpy as np

    if not points:
        return []

    sorted_pts = sorted(points, key=lambda p: (p["bortle_class"], p["distance_miles"]))
    n = len(sorted_pts)

    if n == 1:
        return list(sorted_pts)

    # Build full pairwise haversine distance matrix in one vectorised pass.
    lats = np.radians(np.array([p["lat"] for p in sorted_pts], dtype=np.float64))
    lons = np.radians(np.array([p["lon"] for p in sorted_pts], dtype=np.float64))
    dlat = lats[:, None] - lats[None, :]
    dlon = lons[:, None] - lons[None, :]
    a = (np.sin(dlat / 2) ** 2
         + np.cos(lats[:, None]) * np.cos(lats[None, :]) * np.sin(dlon / 2) ** 2)
    dist_matrix = 2.0 * 3958.8 * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))

    absorbed = np.zeros(n, dtype=bool)
    clusters: list = []

    for i in range(n):
        if absorbed[i]:
            continue
        clusters.append(sorted_pts[i])
        # Mark all j > i that are within merge_miles of this cluster centre.
        tail = dist_matrix[i, i + 1 :]
        absorbed[i + 1 :][tail <= merge_miles] = True

    return clusters

def _tags_to_priority(tags: dict) -> int:
    """Return _AREA_PRIORITY int from an OSM element's tags dict."""
    name     = tags.get("name", "")
    boundary = tags.get("boundary", "")
    landuse  = tags.get("landuse",  "")
    leisure  = tags.get("leisure",  "")
    if "wilderness" in name.lower():
        return _AREA_PRIORITY["wilderness"]
    if boundary == "national_park":
        return _AREA_PRIORITY["national_park"]
    if boundary in ("protected_area", "national_forest"):
        return _AREA_PRIORITY.get(boundary, 3)
    if leisure == "nature_reserve":
        return _AREA_PRIORITY["nature_reserve"]
    if landuse == "forest":
        return _AREA_PRIORITY["forest"]
    return 10


def _overpass_natural_areas_in_radius(
    lat: float, lon: float, radius_miles: int
) -> list[dict]:
    """
    Fetch all named protected/natural areas whose boundary intersects a circle
    around (lat, lon).  One HTTP call covers the entire search area.

    Returns list of dicts: {name, minlat, minlon, maxlat, maxlon, priority}
    Bounding-box corners come from "out bb tags" — used in _best_area_name_for_cluster
    to test containment rather than mere proximity to centre.
    Cached per origin coordinate + radius for 90 days.
    """
    cache_key = f"overpass_areas2|{lat:.2f}|{lon:.2f}|{radius_miles}"
    cached    = cache.get(cache_key)
    if cached is not None:
        return cached

    radius_m = int(radius_miles * 1609.344 * 1.15)   # +15 % margin for edge-overlap
    # Single around: lookup with an (if:) tag filter — ~3× faster than 5 separate
    # around: sub-queries because Overpass performs only one spatial index scan.
    # "out bb tags" returns the bounding-box corners so we can test containment.
    query = (
        f"[out:json][timeout:30];\n"
        f'relation(around:{radius_m},{lat:.4f},{lon:.4f})["name"]'
        f'(if: t["boundary"]=="national_park" || t["boundary"]=="national_forest" || '
        f't["boundary"]=="protected_area" || t["leisure"]=="nature_reserve" || '
        f't["landuse"]=="forest");\n'
        f"out bb tags;"
    )

    params = urllib.parse.urlencode({"data": query})
    url    = f"{_OVERPASS_URL}?{params}"
    # _rl.acquire() sits outside the try: a bug in rate_limiter.py's pacing
    # itself should crash loudly, not get swallowed and cached as "no areas
    # found" alongside a genuine Overpass failure.
    with _rl.acquire("overpass"):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "DarkHours/1.0 (light-pollution-research)"},
            )
            with _http.urlopen(req, timeout=35) as resp:
                data = json.loads(resp.read())
        except Exception as e:
            log.debug("Overpass areas-in-radius failed for (%.4f, %.4f): %s", lat, lon, e)
            cache.set(cache_key, [], ttl_seconds=300)   # short cache on failure
            return []

    areas = []
    for el in data.get("elements", []):
        tags   = el.get("tags", {})
        name   = tags.get("name")
        bounds = el.get("bounds", {})
        if not name or not bounds:
            continue
        # OSM sometimes packs multiple names with ";" — keep the longest segment
        # e.g. "Abbotts Bridge Unit;CRNRA - Abbotts Bridge Unit" → "CRNRA - Abbotts Bridge Unit"
        if ";" in name:
            name = max(name.split(";"), key=len).strip()
        areas.append({
            "name":     name,
            "minlat":   bounds["minlat"],
            "maxlat":   bounds["maxlat"],
            "minlon":   bounds["minlon"],
            "maxlon":   bounds["maxlon"],
            "priority": _tags_to_priority(tags),
        })

    log.debug("Overpass areas-in-radius: %d areas found for (%.4f, %.4f)", len(areas), lat, lon)
    cache.set(cache_key, areas, ttl_seconds=_GEO_CACHE_TTL)
    return areas


# National forests have bboxes 60–135 miles wide — far too coarse for
# containment matching (the rectangle includes towns, private land, gaps).
# Wilderness areas and monuments are 5–20 miles wide and are reliable.
# Only trust bbox containment when the bbox is compact enough.
_MAX_BBOX_MILES = 45.0


def _bbox_width_miles(area: dict) -> float:
    """Return the larger of the two bbox dimensions in miles."""
    dlat = (area["maxlat"] - area["minlat"]) * 69.0
    mid_lat = (area["minlat"] + area["maxlat"]) / 2
    dlon = (area["maxlon"] - area["minlon"]) * 69.0 * math.cos(math.radians(mid_lat))
    return max(dlat, dlon)


def _best_area_name_for_cluster(
    cluster_lat: float,
    cluster_lon: float,
    areas: list[dict],
) -> str | None:
    """
    CPU-only: find the best named area for a dark-sky cluster.

    Uses bounding-box containment (from "out bb tags").  Among all containing
    areas, picks the highest-priority one; breaks ties by the smallest bbox
    (more specific area wins).  Priority order: 0=wilderness, 1=monument,
    2=national park/forest/preserve/other.
    """
    best_name, best_priority, best_bbox_area = None, 999, float("inf")

    for area in areas:
        # Bounding-box containment check
        if not (area["minlat"] <= cluster_lat <= area["maxlat"] and
                area["minlon"] <= cluster_lon <= area["maxlon"]):
            continue

        p = area["priority"]
        # Prefer higher priority; break ties by smaller bbox (more specific area)
        bbox_area = ((area["maxlat"] - area["minlat"]) *
                     (area["maxlon"] - area["minlon"]))
        if p < best_priority or (p == best_priority and bbox_area < best_bbox_area):
            best_priority, best_name, best_bbox_area = p, area["name"], bbox_area

    return best_name


def _nominatim_settlement(lat: float, lon: float) -> str | None:
    """
    Reverse-geocode (lat, lon) via Nominatim to a city/town name.
    Returns "City, ST" for US locations, "City" elsewhere, or None for rural areas.
    Results cached for 90 days.
    """
    cache_key = f"nominatim_rev|{lat:.3f}|{lon:.3f}"
    cached    = cache.get(cache_key)
    if cached is not None:
        return cached or None

    # Before the rate-limit pacing: a skipped call shouldn't pay the pacing cost.
    if not _cb.allow("nominatim"):
        log.debug("Nominatim reverse geocode skipped — circuit open")
        return None

    params = urllib.parse.urlencode({
        "lat": f"{lat:.4f}", "lon": f"{lon:.4f}",
        "format": "json", "zoom": "16", "addressdetails": "1",
    })
    url = f"{_NOMINATIM_URL}?{params}"
    # _rl.acquire() sits outside the try: a bug in rate_limiter.py's pacing
    # itself should crash loudly, not get misattributed to Nominatim and trip
    # the shared circuit breaker (which location.py's geocoding shares too).
    with _rl.acquire("nominatim"):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "DarkHours/1.0 (light-pollution-research)"},
            )
            with _http.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            _ph.record("nominatim", "ok")
            _cb.on_success("nominatim")
        except Exception as e:
            _ph.record("nominatim", "error", str(e)[:120])
            _cb.on_failure("nominatim")
            log.debug("Nominatim lookup failed for (%.4f, %.4f): %s", lat, lon, e)
            return None

    address    = data.get("address", {})
    # Check progressively less specific place types before giving up
    name = (address.get("city") or address.get("town") or address.get("village")
            or address.get("hamlet") or address.get("suburb") or address.get("municipality"))
    state_code = address.get("ISO3166-2-lvl4", "")   # e.g. "US-AZ"
    state_abbr = state_code.split("-")[-1] if "-" in state_code else ""
    county_raw = address.get("county", "")

    if not name:
        # Last resort: strip "County"/"Parish" suffix and use that
        name = (county_raw.replace(" County", "").replace(" Parish", "").strip()) or None

    result = f"{name}, {state_abbr}" if (name and state_abbr) else name or ""

    if not result:
        # No state AND no county → ocean, large lake, or international waters.
        # Grid sample points over water are dark simply because no one lives there;
        # they're useless as observing sites and should be excluded from results.
        if not county_raw and not address.get("state"):
            cache.set(cache_key, _OVER_WATER, ttl_seconds=_GEO_CACHE_TTL)
            return _OVER_WATER
        # Has state/country context but no settlement — cache briefly and return None
        cache.set(cache_key, "", ttl_seconds=86400)
        return None

    cache.set(cache_key, result, ttl_seconds=_GEO_CACHE_TTL)
    # Side-cache county-derived city name so find_nearby() can broaden origin exclusions
    # without a second API call.  e.g. origin=Culver City → also exclude "Los Angeles, CA".
    if county_raw and state_abbr and name:
        _cc = county_raw.replace(" County", "").replace(" Parish", "").strip()
        if _cc and _cc != name:
            cache.set(f"nominatim_county|{lat:.3f}|{lon:.3f}",
                      f"{_cc}, {state_abbr}", ttl_seconds=_GEO_CACHE_TTL)
    return result


def _aws_location_settlement(lat: float, lon: float) -> str | None:
    """
    Reverse-geocode (lat, lon) via AWS Location Service (aws backend only).

    Same contract as _nominatim_settlement: returns "City, ST" / "City" /
    _OVER_WATER sentinel / None.  Results are cached identically so the
    two implementations are interchangeable.
    """
    cache_key = f"nominatim_rev|{lat:.3f}|{lon:.3f}"   # reuse same cache namespace
    cached = cache.get(cache_key)
    if cached is not None:
        return cached or None

    if not _cb.allow("aws_location"):
        log.debug("AWS Location reverse geocode skipped — circuit open")
        return None

    index_name = os.environ.get("PYNIGHTSKY_PLACE_INDEX", "pynightsky-place-index")
    try:
        client = _location()
        resp = client.search_place_index_for_position(
            IndexName=index_name,
            Position=[lon, lat],        # AWS expects [lon, lat]
            MaxResults=1,
        )
        _ph.record("aws_location", "ok")
        _cb.on_success("aws_location")
    except Exception as e:
        _ph.record("aws_location", "error", _ph.aws_error_detail(e))
        _cb.on_failure("aws_location")
        log.debug("AWS Location reverse geocode failed for (%.4f, %.4f): %s", lat, lon, e)
        return None

    results = resp.get("Results", [])
    if not results:
        cache.set(cache_key, _OVER_WATER, ttl_seconds=_GEO_CACHE_TTL)
        return _OVER_WATER

    place = results[0]["Place"]
    label = place.get("Label", "")
    municipality = place.get("Municipality", "")
    sub_region = place.get("SubRegion", "")
    region = place.get("Region", "")

    # Walk label backwards to find the 2-char US state code; the element immediately
    # before it is the authoritative city name.  This avoids neighbourhood artifacts
    # where Municipality can be a district ("Brickell") rather than the city ("Miami").
    # label forms: "City, ST, USA" / "District, City, ST, USA" / "Street, City, ST, USA"
    parts = [p.strip() for p in label.split(",")]
    state_abbr = ""
    city_from_label = ""
    for i in range(len(parts) - 1, 0, -1):
        part = parts[i]
        if len(part) == 2 and part.isalpha() and part.isupper():
            state_abbr = part
            candidate = parts[i - 1]
            # Skip if street number (starts with digit); fall back to municipality/sub_region
            if candidate and not candidate[0].isdigit():
                city_from_label = candidate
            break

    # Preference: city extracted from label > Municipality > SubRegion (strip county suffix)
    name = city_from_label or municipality
    if not name and sub_region:
        name = sub_region.replace(" County", "").replace(" Parish", "").strip()

    result = f"{name}, {state_abbr}" if (name and state_abbr) else name or ""

    if not result:
        if not region:
            cache.set(cache_key, _OVER_WATER, ttl_seconds=_GEO_CACHE_TTL)
            return _OVER_WATER
        cache.set(cache_key, "", ttl_seconds=86400)
        return None

    cache.set(cache_key, result, ttl_seconds=_GEO_CACHE_TTL)
    # Side-cache sub_region-derived city for origin exclusion (same key as Nominatim
    # county cache) so _get_nominatim_county_city() works on both backends.
    if sub_region and state_abbr and name:
        _sr = sub_region.replace(" County", "").replace(" Parish", "").strip()
        if _sr and _sr != name:
            cache.set(f"nominatim_county|{lat:.3f}|{lon:.3f}",
                      f"{_sr}, {state_abbr}", ttl_seconds=_GEO_CACHE_TTL)
    return result


def _settlement(lat: float, lon: float) -> str | None:
    """Dispatch to AWS Location or Nominatim based on the active backend."""
    if ports.get_backend()._name == "aws":
        return _aws_location_settlement(lat, lon)
    return _nominatim_settlement(lat, lon)


def _get_nominatim_county_city(lat: float, lon: float) -> "str | None":
    """Return the county-derived city name cached by _nominatim_settlement(), or None."""
    return cache.get(f"nominatim_county|{lat:.3f}|{lon:.3f}") or None


# ---------------------------------------------------------------------------
# PAD-US H3 spatial index helpers
# ---------------------------------------------------------------------------

def _padus_h3_path() -> "Path | None":
    """Resolve the H3 index (.npz) path, trying env override → repo layout → Lambda layout."""
    env_override = os.environ.get("PYNIGHTSKY_PADUS_H3_PATH")
    if env_override:
        p = Path(env_override)
        return p if p.exists() else None
    for candidate in (
        Path(__file__).parent.parent / "cache" / _PADUS_H3_FILENAME,
        Path("/app/cache") / _PADUS_H3_FILENAME,
    ):
        if candidate.exists():
            return candidate
    return None


class _PadusIndex:
    """Columnar PAD-US H3 index: a sorted uint64 cell array plus parallel blacklist
    and dictionary-encoded name arrays. Replaces a ~1.4M-entry Python dict — the dict
    build dominated worker cold starts (~1.8 s locally, 5-24 s on Lambda's throttled
    vCPU). Lookups binary-search the cell array (see _padus_h3_lookup); the name is
    materialised only on a hit via ``names[name_codes[i]]``. Read from a compressed
    .npz with numpy only (no pyarrow)."""

    __slots__ = ("cells", "name_codes", "names", "blacklist")

    def __init__(self, cells, name_codes, names, blacklist):
        self.cells = cells              # np.ndarray[uint64], ascending
        self.name_codes = name_codes    # np.ndarray[uint32], index into names, aligned to cells
        self.names = names              # list[str], unique names (dictionary values)
        self.blacklist = blacklist      # np.ndarray[bool], aligned to cells


def _load_padus_h3_index() -> "_PadusIndex | None":
    """Lazy-load the PAD-US H3 index once per process; return the cached index after.

    The index is columnar (see _PadusIndex), so loading is a numpy .npz read rather
    than a ~1.4M-object Python dict build. Returns None (and caches that failure) if
    h3/numpy is unavailable, the .npz is missing, or the read fails — callers degrade
    gracefully to Tier 2/3.
    """
    global _padus_h3_cache
    if _padus_h3_cache is _PADUS_UNAVAILABLE:
        return None
    if _padus_h3_cache is not None:
        return _padus_h3_cache  # type: ignore[return-value]

    if not _HAS_H3:
        _padus_h3_cache = _PADUS_UNAVAILABLE
        return None

    path = _padus_h3_path()
    if path is None:
        log.debug("PAD-US H3 index (.npz) not found; Tier-1 spatial filter disabled.")
        _padus_h3_cache = _PADUS_UNAVAILABLE
        return None

    try:
        import numpy as np
        with np.load(path) as npz:
            cells      = npz["cells"].astype(np.uint64, copy=False)
            name_codes = npz["name_codes"].astype(np.uint32, copy=False)
            blacklist  = npz["blacklist"].astype(bool, copy=False)
            names_blob = npz["names_blob"].tobytes()
        # Dictionary values: unique names joined on NUL (see convert_padus_parquet_to_npz).
        names = names_blob.decode("utf-8").split("\x00") if names_blob else []
        # The .npz is written sorted by cell, so np.searchsorted is valid. Guard
        # cheaply (~ms) and sort all three together if it ever isn't.
        if cells.size and not bool(np.all(cells[:-1] <= cells[1:])):
            order      = np.argsort(cells, kind="stable")
            cells      = cells[order]
            name_codes = name_codes[order]
            blacklist  = blacklist[order]
        _padus_h3_cache = _PadusIndex(cells, name_codes, names, blacklist)
        log.debug("PAD-US H3 index loaded: %d cells (numpy .npz).", cells.size)
    except Exception as exc:
        log.debug("PAD-US H3 index load failed: %s", exc)
        _padus_h3_cache = _PADUS_UNAVAILABLE
        return None

    return _padus_h3_cache  # type: ignore[return-value]


def _padus_h3_lookup(
    lat: float,
    lon: float,
    index: "_PadusIndex",
) -> "tuple[str, bool] | None":
    """Return (Unit_Nm, is_blacklisted) for the H3 cell at (lat, lon), or None.

    Binary-searches the sorted uint64 cell array; the name is materialised from the
    Arrow array only on a hit.
    """
    import numpy as np
    cell  = _h3_lib.str_to_int(_h3_lib.latlng_to_cell(lat, lon, 7))
    cells = index.cells
    i = int(np.searchsorted(cells, np.uint64(cell)))
    if i < cells.size and cells[i] == cell:
        return (index.names[int(index.name_codes[i])], bool(index.blacklist[i]))
    return None


def _poi_h3_path() -> "Path | None":
    """Resolve the OSM POI index (.npz) path: env override → repo layout → Lambda layout."""
    env_override = os.environ.get("PYNIGHTSKY_POI_H3_PATH")
    if env_override:
        p = Path(env_override)
        return p if p.exists() else None
    for candidate in (
        Path(__file__).parent.parent / "cache" / _POI_H3_FILENAME,
        Path("/app/cache") / _POI_H3_FILENAME,
    ):
        if candidate.exists():
            return candidate
    return None


def _lake_mask_path() -> "Path | None":
    """Resolve the lake mask (.npz) path: env override → repo layout → Lambda layout."""
    env_override = os.environ.get("PYNIGHTSKY_LAKE_MASK_PATH")
    if env_override:
        p = Path(env_override)
        return p if p.exists() else None
    for candidate in (
        Path(__file__).parent.parent / "cache" / _LAKE_MASK_FILENAME,
        Path("/app/cache") / _LAKE_MASK_FILENAME,
    ):
        if candidate.exists():
            return candidate
    return None


class _LakeMask:
    """Cells whose center is on a lake, as sorted runs of flat indices (row * width + col)
    on the VIIRS 15-arc-second grid. See scripts/build_lake_mask.py and docs/LAKE_MASK.md."""

    __slots__ = ("starts", "lengths", "west", "north", "per_deg", "width", "height")

    def __init__(self, starts, lengths, grid):
        self.starts = starts            # np.ndarray[int64], ascending
        self.lengths = lengths          # np.ndarray[uint16], cells in each run
        self.west, self.north, self.per_deg = (float(v) for v in grid[:3])
        self.width, self.height = int(grid[3]), int(grid[4])

    def contains(self, lats, lons) -> "np.ndarray":
        """Bool array: True where the center of the point's cell is on a lake."""
        import numpy as np
        row = np.floor((self.north - np.asarray(lats, dtype=np.float64)) * self.per_deg)
        col = np.floor((np.asarray(lons, dtype=np.float64) - self.west) * self.per_deg)
        row = row.astype(np.int64)
        flat = row * self.width + col.astype(np.int64) % self.width
        on_grid = (row >= 0) & (row < self.height)
        if self.starts.size == 0 or not bool(on_grid.any()):
            return np.zeros(flat.shape, dtype=bool)
        # Search only the runs near the queried points; the mask is global.
        lo = max(0, int(np.searchsorted(self.starts, flat[on_grid].min(), side="right")) - 1)
        hi = int(np.searchsorted(self.starts, flat[on_grid].max(), side="right"))
        if hi <= lo:
            return np.zeros(flat.shape, dtype=bool)
        starts, lengths = self.starts[lo:hi], self.lengths[lo:hi]
        i = np.searchsorted(starts, flat, side="right") - 1
        return on_grid & (i >= 0) & (flat - starts[i] < lengths[i])


def _load_lake_mask() -> "_LakeMask | None":
    """Lazy-load the lake mask once per process; cache the result.

    Returns None (and caches that failure) if the .npz is missing or unreadable, in which
    case find_nearby falls back to ocean-only filtering.
    """
    global _lake_mask_cache
    if _lake_mask_cache is _LAKE_MASK_UNAVAILABLE:
        return None
    if _lake_mask_cache is not None:
        return _lake_mask_cache  # type: ignore[return-value]

    path = _lake_mask_path()
    if path is None:
        log.debug("Lake mask (.npz) not found; inland-water filter disabled.")
        _lake_mask_cache = _LAKE_MASK_UNAVAILABLE
        return None

    try:
        import numpy as np
        with np.load(path) as npz:
            starts  = np.cumsum(npz["start_deltas"], dtype=np.int64)
            lengths = npz["lengths"]
            grid    = npz["grid"]
        _lake_mask_cache = _LakeMask(starts, lengths, grid)
        log.debug("Lake mask loaded: %d runs.", starts.size)
    except Exception as exc:
        log.debug("Lake mask load failed: %s", exc)
        _lake_mask_cache = _LAKE_MASK_UNAVAILABLE
        return None

    return _lake_mask_cache  # type: ignore[return-value]


class _PoiIndex:
    """Columnar OSM POI index: parallel arrays keyed by H3 res-7 cell (one routable POI
    per cell). Unlike PAD-US it carries each POI's true coordinate (lats/lons), because
    the POI is the routing destination — find_nearby projects these into the dark-sky
    raster mask rather than binary-searching cells. Read from a compressed .npz with
    numpy only. See scripts/osm_poi_builder.py and docs/OSM_POI_INDEX.md."""

    __slots__ = ("cells", "lats", "lons", "name_codes", "names", "poi_types", "stops")

    def __init__(self, cells, lats, lons, name_codes, names, poi_types, stops=None):
        self.cells = cells              # np.ndarray[uint64], ascending (build-time dedup key)
        self.lats = lats                # np.ndarray[float32], the routable POI latitude
        self.lons = lons                # np.ndarray[float32], the routable POI longitude
        self.name_codes = name_codes    # np.ndarray[uint32], index into names, aligned
        self.names = names              # list[str], unique names (dictionary values)
        self.poi_types = poi_types      # np.ndarray[uint8], index into _POI_TYPE_LABELS
        # (n, 4) float32: where to park (lat, lon; NaN = drive to the POI itself), the walk from
        # there in miles, and 1 if the road in has a gate. None when the index file predates
        # parking data.
        self.stops = stops


def _load_poi_h3_index() -> "_PoiIndex | None":
    """Lazy-load the routable OSM POI index once per process; cache the result.

    Returns None (and caches that failure) if h3/numpy is unavailable, the .npz is
    missing, or the read fails — callers degrade gracefully to raw-pixel extraction.
    Mirrors _load_padus_h3_index so the worker prewarm primes both the same way.
    """
    global _poi_h3_cache
    if _poi_h3_cache is _POI_UNAVAILABLE:
        return None
    if _poi_h3_cache is not None:
        return _poi_h3_cache  # type: ignore[return-value]

    if not _HAS_H3:
        _poi_h3_cache = _POI_UNAVAILABLE
        return None

    path = _poi_h3_path()
    if path is None:
        log.debug("OSM POI index (.npz) not found; POI-first reachability disabled.")
        _poi_h3_cache = _POI_UNAVAILABLE
        return None

    try:
        import numpy as np
        with np.load(path) as npz:
            cells      = npz["cells"].astype(np.uint64, copy=False)
            lats       = npz["lats"].astype(np.float32, copy=False)
            lons       = npz["lons"].astype(np.float32, copy=False)
            name_codes = npz["name_codes"].astype(np.uint32, copy=False)
            poi_types  = npz["poi_types"].astype(np.uint8, copy=False)
            names_blob = npz["names_blob"].tobytes()
            stops = None
            if "stop_lats" in npz.files:
                ferry = (npz["ferry"] if "ferry" in npz.files
                         else np.zeros(npz["stop_lats"].size, dtype=bool))
                stops = np.column_stack([npz["stop_lats"], npz["stop_lons"], npz["walk_miles"],
                                         npz["gated"], ferry])
        names = names_blob.decode("utf-8").split("\x00") if names_blob else []
        _poi_h3_cache = _PoiIndex(cells, lats, lons, name_codes, names, poi_types, stops)
        log.debug("OSM POI index loaded: %d POIs (numpy .npz).", cells.size)
    except Exception as exc:
        log.debug("OSM POI index load failed: %s", exc)
        _poi_h3_cache = _POI_UNAVAILABLE
        return None

    return _poi_h3_cache  # type: ignore[return-value]


def _extract_poi_candidates(
    poi_index: "_PoiIndex",
    dark_mask: "np.ndarray",
    bortle_arr: "np.ndarray",
    sqm_arr: "np.ndarray",
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    origin_lat: float,
    origin_lon: float,
    lat_grid: "np.ndarray | None" = None,
    lon_grid: "np.ndarray | None" = None,
) -> list:
    """Return candidate dicts for POIs that fall on a dark pixel (is_poi=True).

    Pure numpy + the in-memory index (no I/O). Bbox-prefilters the index to the search
    window, finds the raster pixel each surviving POI is in, and keeps those whose pixel is
    dark. lat_grid/lon_grid are the pixel centers from _window_pixel_grid; without them the
    window's own bounds are used, which can be off by a pixel.
    The POI's *true* coordinate is the destination; bortle/sqm are sampled at the pixel.
    """
    import numpy as np

    rows, cols = dark_mask.shape
    if rows == 0 or cols == 0 or poi_index.cells.size == 0:
        return []

    lats = poi_index.lats
    lons = poi_index.lons
    in_bbox = (lats >= min_lat) & (lats <= max_lat) & (lons >= min_lon) & (lons <= max_lon)
    idx = np.where(in_bbox)[0]
    if idx.size == 0:
        return []

    # Centers of the first and last row and column. Evenly spaced, so the nearest center to a
    # POI is the pixel it is in.
    plat = lats[idx].astype(np.float64)
    plon = lons[idx].astype(np.float64)
    top, bottom, left, right = max_lat, min_lat, min_lon, max_lon
    if lat_grid is not None and lon_grid is not None:
        top, bottom = float(lat_grid[0, 0]), float(lat_grid[-1, 0])
        left, right = float(lon_grid[0, 0]), float(lon_grid[0, -1])
    if top == bottom or left == right:
        return []
    r = np.rint((top - plat) / (top - bottom) * (rows - 1)).astype(np.int64)
    c = np.rint((plon - left) / (right - left) * (cols - 1)).astype(np.int64)
    np.clip(r, 0, rows - 1, out=r)
    np.clip(c, 0, cols - 1, out=c)

    hit = dark_mask[r, c]
    if not bool(hit.any()):
        return []

    sel = np.where(hit)[0]
    candidates = []
    for k in sel:
        gi = int(idx[k])
        plat_k = float(plat[k])
        plon_k = float(plon[k])
        rr, cc = int(r[k]), int(c[k])
        _sqm = float(sqm_arr[rr, cc])
        candidates.append({
            "lat":            plat_k,
            "lon":            plon_k,
            "bortle_class":   int(bortle_arr[rr, cc]),
            "sqm":            None if np.isnan(_sqm) else _sqm,
            "distance_miles": round(_haversine_miles(origin_lat, origin_lon, plat_k, plon_k), 1),
            "direction":      _bearing_label(origin_lat, origin_lon, plat_k, plon_k),
            "name":           poi_index.names[int(poi_index.name_codes[gi])],
            "is_poi":         True,
            "poi_type":       _POI_TYPE_LABELS[int(poi_index.poi_types[gi])],
            **_parking_fields(poi_index, gi),
        })
    return candidates


def _parking_fields(poi_index: "_PoiIndex", i: int) -> dict:
    """Where to park for POI row i: park_lat, park_lon and walk_miles, each None if unknown;
    gated, True when the road in has a gate; ferry, True when the only road in is by car ferry."""
    lat, lon, walk, gated, ferry = ((None,) * 5 if poi_index.stops is None
                                    else (None if v != v else float(v) for v in poi_index.stops[i]))
    return {"park_lat": lat, "park_lon": lon,
            "walk_miles": None if walk is None else round(walk, 2), "gated": bool(gated),
            "ferry": bool(ferry)}


def _poi_h3_lookup(
    lat: float,
    lon: float,
    index: "_PoiIndex",
) -> "tuple[str, str] | None":
    """Return (name, poi_type) for the H3 res-7 cell at (lat, lon), or None.

    Point-lookup mirror of _padus_h3_lookup, binary-searching the same sorted uint64
    cell array _extract_poi_candidates scans by bbox. Used to verify/derive a display
    name for an arbitrary (lat, lon) — e.g. a coordinate a user navigated straight to —
    against the trusted, offline-built POI index rather than trusting client input.
    """
    import numpy as np
    cell  = _h3_lib.str_to_int(_h3_lib.latlng_to_cell(lat, lon, 7))
    cells = index.cells
    i = int(np.searchsorted(cells, np.uint64(cell)))
    if i < cells.size and cells[i] == cell:
        return (index.names[int(index.name_codes[i])], _POI_TYPE_LABELS[int(index.poi_types[i])])
    return None


def _poi_parking(lat: float, lon: float) -> "dict | None":
    """Where to park for the POI at exactly this spot: lat, lon, walk_miles, gated and ferry.

    None when no POI is there, or when you can drive to it. Unlike the name lookup, which
    covers the whole H3 cell, this needs the POI itself to be within ~80 m.
    """
    if not _HAS_H3 or not _is_in_us(lat, lon):
        return None
    index = _load_poi_h3_index()
    if index is None or index.stops is None:
        return None
    import numpy as np
    cell = _h3_lib.str_to_int(_h3_lib.latlng_to_cell(lat, lon, 7))
    i = int(np.searchsorted(index.cells, np.uint64(cell)))
    if i >= index.cells.size or index.cells[i] != cell:
        return None
    if _haversine_miles(lat, lon, float(index.lats[i]), float(index.lons[i])) > 0.05:
        return None
    spot = _parking_fields(index, i)
    if spot["park_lat"] is None:
        return None
    return {"lat": spot["park_lat"], "lon": spot["park_lon"],
            "walk_miles": spot["walk_miles"], "gated": spot["gated"], "ferry": spot["ferry"]}


def _poi_reverse_name(lat: float, lon: float) -> "str | None":
    """Resolve (lat, lon) to a verified "POI, Area" display name, or None if no POI
    covers this point.

    Both the POI and the area name come from local, offline-built indexes (the same
    ones find_nearby uses) — never from client input — so the result can't be spoofed
    by a crafted URL. A POI on PAD-US-blacklisted (military/tribal/restricted) land is
    discarded, matching _offline_tier_name's rule for surfaced results.
    """
    if not _is_in_us(lat, lon):
        return None
    poi_index = _load_poi_h3_index()
    if poi_index is None:
        return None
    try:
        hit = _poi_h3_lookup(lat, lon, poi_index)
    except Exception as exc:
        log.debug("POI H3 lookup failed for (%.4f, %.4f): %s", lat, lon, exc)
        return None
    if hit is None:
        return None
    name, _poi_type = hit

    area_name = None
    padus_index = _load_padus_h3_index()
    if padus_index is not None:
        try:
            padus_hit = _padus_h3_lookup(lat, lon, padus_index)
        except Exception as exc:
            log.debug("PAD-US H3 lookup failed for (%.4f, %.4f): %s", lat, lon, exc)
            padus_hit = None
        if padus_hit is not None:
            unit_nm, is_blacklisted = padus_hit
            if is_blacklisted:
                return None  # never surface a name for restricted land
            if _is_good_padus_name(unit_nm):
                area_name = unit_nm

    return f"{name}, {area_name}" if area_name else name


def _is_good_padus_name(unit_nm: "str | None") -> bool:
    """Return True if unit_nm is a meaningful display name for a PAD-US unit.

    Rejects None/empty strings, raw short codes (< 5 chars), names containing
    'unknown', and pure numeric legacy IDs.
    """
    if not unit_nm or not unit_nm.strip():
        return False
    nm = unit_nm.strip()
    if len(nm) < 5:
        return False
    nml = nm.lower()
    if "unknown" in nml:
        return False
    if "unnamed" in nml:
        return False
    if "office" in nml:
        return False
    if nm.isdigit():
        return False
    return True


def _is_in_us(lat: float, lon: float) -> bool:
    """Return True if (lat, lon) falls within the US bounding box (incl. AK, HI)."""
    return (18.0 <= lat <= 72.0) and (-180.0 <= lon <= -66.0)


def _is_us_settlement(name: "str | None") -> bool:
    """True for a _settlement() name ending in a US state code ("Moab, UT").

    _is_in_us is a box that also covers most of Canada and Mexico; this tells them apart.
    """
    return bool(name) and name.rpartition(", ")[2] in _US_STATES


def _on_restricted_land(c: dict, padus_index: "_PadusIndex | None") -> bool:
    """True when the candidate is on a PAD-US blacklisted cell (military, tribal, closed)."""
    return _offline_tier_name(dict(c), padus_index, None)[0] == "discard"


def _dark_threshold(origin_bortle: int) -> int:
    """Bortle ceiling for 'darker than origin' candidates: one class darker, capped at 3.

    Capped at Bortle 3 (the darkest we can reliably surface from a suburban origin) and
    floored so a Bortle 2 origin still requires Bortle 1. A 2-class gap (origin-2) starved
    already-dark origins — a Bortle 3 origin (e.g. Sterling Forest, NY) demanded Bortle 1,
    which doesn't exist in the eastern US, dropping the reachable Bortle 2 Catskills sites.
    One class darker surfaces them, ranked darkest-first; brighter origins (B5+) are
    unchanged (still capped at 3). See docs/PERF_FINDNEARBY / the Sterling Forest case.
    """
    if origin_bortle <= 2:
        return 1
    return min(origin_bortle - 1, 3)


def _offline_tier_name(
    c: dict,
    padus_index: "dict | None",
    natural_areas: "list | None",
) -> "tuple[str, str | None]":
    """Resolve the offline naming tiers (1 PAD-US, 2 Overpass) for one candidate.

    Returns one of:
      ("discard", None) — PAD-US blacklisted cell (military/tribal/restricted land).
      ("name", str)     — named by PAD-US (good Unit_Nm) or an Overpass area match.
      ("tier3", None)   — needs the network reverse-geocoder (Tier 3).

    No I/O beyond the in-memory PAD-US index and Overpass area list, so it is cheap
    to call twice (prefetch planning + the main loop).
    """
    lat, lon = c["lat"], c["lon"]
    # POI-first candidates already carry an OSM name and a routable coordinate, so skip
    # Overpass/_settlement entirely. Still consult PAD-US: never route onto blacklisted
    # (military/tribal/restricted) land even if OSM mapped a POI there.
    if c.get("is_poi"):
        _padus_area: "str | None" = None
        if padus_index is not None:
            try:
                hit = _padus_h3_lookup(lat, lon, padus_index)
                if hit is not None:
                    unit_nm, is_blacklisted = hit
                    if is_blacklisted:
                        return ("discard", None)
                    if _is_good_padus_name(unit_nm):
                        _padus_area = unit_nm
            except Exception as exc:
                log.debug("PAD-US H3 lookup failed for POI (%.4f, %.4f): %s", lat, lon, exc)
        if _padus_area is None and natural_areas:
            _padus_area = _best_area_name_for_cluster(lat, lon, natural_areas)
        if _padus_area:
            c["area_name"] = _padus_area
        return ("name", c["name"])
    padus_verified = False
    if padus_index is not None:
        try:
            hit = _padus_h3_lookup(lat, lon, padus_index)
            if hit is not None:
                unit_nm, is_blacklisted = hit
                if is_blacklisted:
                    return ("discard", None)  # hard stop: restricted land
                padus_verified = True
                if _is_good_padus_name(unit_nm):
                    return ("name", unit_nm)  # optimal hit: no network needed
        except Exception as exc:
            log.debug("PAD-US H3 lookup failed (%.4f, %.4f): %s", lat, lon, exc)
            # treat as miss → fall through to Tier 2
    # Tier 2 only when PAD-US had no polygon hit; never discard on an Overpass miss.
    if not padus_verified and natural_areas:
        nm = _best_area_name_for_cluster(lat, lon, natural_areas)
        if nm:
            return ("name", nm)
    return ("tier3", None)


def _lazy_batch_settlements(
    candidates: list,
    start_idx: int,
    kept_coords: "list[tuple[float, float]]",
    batch_size: int,
    padus_index: "dict | None",
    natural_areas: "list | None",
) -> "tuple[dict, int]":
    """Resolve names for the next up-to-batch_size Tier-3 candidates starting at
    start_idx, scanning forward through `candidates`. Both backends run this same
    scan/gate/resolve algorithm — only batch_size differs (see _jit_geocode_candidates),
    so which candidates get named and in what order is backend-independent; only
    whether a batch's calls happen in parallel or serially differs, matching each
    provider's own policy (AWS Location has no per-second limit; the public Nominatim
    instance forbids parallel/bulk access).

    A candidate is included in the batch only if it's Tier-3 (Tiers 1-2 produced no
    name) and isn't within _NAME_DEDUP_MILES of a coordinate already in kept_coords
    *as known right now* — the same spatial pre-dedup the main loop itself applies.
    Because kept_coords keeps growing as the main loop consumes results, a candidate
    resolved here can occasionally turn out to be spatially superseded by the time the
    loop actually reaches it (an intervening candidate within this same batch got
    kept, and is close enough to invalidate a later one) — the main loop's existing
    prefetch-map-miss fallback (a direct _settlement() call) already covers that rare
    case, so it costs nothing extra to allow for.

    Returns ({(round(lat,3), round(lon,3)): settlement_result}, next_idx) — next_idx
    is how far the scan got, so the next call can resume from there instead of
    re-scanning candidates already classified.
    """
    reps_needed: list = []
    idx = start_idx
    n = len(candidates)
    while idx < n and len(reps_needed) < batch_size:
        c = candidates[idx]
        lat, lon = c["lat"], c["lon"]
        kind, _ = _offline_tier_name(c, padus_index, natural_areas)
        if kind == "tier3" and not any(
            _haversine_miles(lat, lon, klat, klon) <= _NAME_DEDUP_MILES
            for klat, klon in kept_coords
        ):
            reps_needed.append(c)
        idx += 1
    if not reps_needed:
        return {}, idx

    # Cluster first (mirrors the serial path's own spatial dedup — adjacent dark
    # pixels reverse-geocode to the same settlement) so a batch that scanned several
    # nearby candidates still issues only one call per ~8 mi area. Skipped for a
    # single-candidate batch (batch_size=1, i.e. local): clustering one point is a
    # no-op, and _cluster_points requires a 'bortle_class' key this call site's
    # caller doesn't always populate on minimal candidate dicts.
    reps = reps_needed if len(reps_needed) <= 1 else \
        _cluster_points(reps_needed, merge_miles=_NAME_DEDUP_MILES)
    out: dict = {}
    if len(reps) > 1 and batch_size > 1:
        workers = min(_GEOCODE_MAX_WORKERS, len(reps))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(_settlement, c["lat"], c["lon"]): c for c in reps}
            for fut in futures:
                c = futures[fut]
                try:
                    out[(round(c["lat"], 3), round(c["lon"], 3))] = fut.result()
                except Exception as exc:
                    log.debug("batch settlement failed (%.4f, %.4f): %s",
                              c["lat"], c["lon"], exc)
    else:
        for c in reps:
            out[(round(c["lat"], 3), round(c["lon"], 3))] = _settlement(c["lat"], c["lon"])
    return out, idx


def _jit_geocode_candidates(
    candidates: list,
    max_results: int,
    natural_areas: list | None = None,
    *,
    padus_index: "dict | None" = None,
    exclude: "set[str] | None" = None,
) -> list:
    """Reverse-geocode candidates with a three-tier naming strategy.

    Tier 1 — PAD-US H3 spatial index (when padus_index is not None):
      Blacklisted cell      → candidate discarded (military/tribal/restricted).
      Non-blacklisted + good Unit_Nm → name used; Overpass and _settlement() skipped.
      Non-blacklisted + junk Unit_Nm → PAD-US-verified; falls to Tier 3 for naming.
      No PAD-US cell hit    → falls to Tier 2.

    Tier 2 — Overpass natural areas (naming only, not gating):
      Reached only when PAD-US had no polygon hit. Match → use the area name;
      no match → fall through to Tier 3 (never discard on an Overpass miss).

    Tier 3 — Reverse geocoder (_settlement):
      Reached when Tiers 1-2 produced no name. _OVER_WATER → candidate discarded;
      None → coordinate fallback used.

    Concurrency: both backends walk the exact same lazy, on-demand algorithm — a
    small forward-looking batch of Tier-3 candidates is resolved just before the
    loop needs the first one in it (see _lazy_batch_settlements), never further
    ahead than that, so which candidates get named is identical either way. Only
    batch_size differs: _GEOCODE_MAX_WORKERS (resolved in parallel) on the aws
    backend (AWS Location has no per-second policy), 1 (serial) on local — the
    public Nominatim instance forbids parallel/bulk access, and batch_size=1
    degenerates to exactly one _settlement() call per candidate, in order, with
    no look-ahead at all.

    Dedup: each unique name appears at most once. Tier-3 candidates also get a spatial
    pre-dedup (see _NAME_DEDUP_MILES) that skips a candidate adjacent to an
    already-named result. max_results cap unchanged.
    """
    seen_keys: set[str] = set(exclude) if exclude else set()
    dark_clusters: list = []
    kept_coords: list[tuple[float, float]] = []   # (lat, lon) of accepted results

    batch_size = _GEOCODE_MAX_WORKERS if ports.get_backend()._name == "aws" else 1
    resolved: dict = {}
    scan_idx = 0   # how far _lazy_batch_settlements has scanned candidates so far

    for i, c in enumerate(candidates):
        lat, lon = c["lat"], c["lon"]
        kind, name = _offline_tier_name(c, padus_index, natural_areas)
        if kind == "discard":
            continue  # PAD-US blacklist: military/tribal/restricted land

        if kind == "tier3":
            # Spatial pre-dedup: skip when within _NAME_DEDUP_MILES of an already-kept
            # result — adjacent dark pixels reverse-geocode to the same settlement, so
            # probing them only yields a duplicate name. Profiling a Phoenix search
            # found 36 of 43 probes were such duplicates (median 5.3 mi from their kept
            # twin), the single largest contributor to find_nearby latency.
            if any(_haversine_miles(lat, lon, klat, klon) <= _NAME_DEDUP_MILES
                   for klat, klon in kept_coords):
                continue
            key = (round(lat, 3), round(lon, 3))
            if key not in resolved:
                more, scan_idx = _lazy_batch_settlements(
                    candidates, max(scan_idx, i), kept_coords, batch_size,
                    padus_index, natural_areas)
                resolved.update(more)
            # A miss here means this candidate's spatial eligibility changed between
            # being batch-scanned and the loop reaching it (see _lazy_batch_settlements'
            # docstring) — falls back to a single direct call, same as before.
            name = resolved[key] if key in resolved else _settlement(lat, lon)
            if name == _OVER_WATER:
                continue
            if not name:
                name = f"{lat:.2f}°, {lon:.2f}°"

        # ── Dedup and accumulate ──────────────────────────────────────────────
        if name in seen_keys:
            continue
        seen_keys.add(name)
        c["name"] = name
        dark_clusters.append(c)
        kept_coords.append((lat, lon))
        if len(dark_clusters) == max_results:
            break
    return dark_clusters


# ---------------------------------------------------------------------------
# find_nearby profiling (opt-in via PYNIGHTSKY_PROFILE=1)
# ---------------------------------------------------------------------------
# find_nearby has three very different cost centres — disk-bound raster window
# reads, CPU-bound numpy/scipy passes, and network-bound reverse-geocoding whose
# cost is dominated by cache misses (each Nominatim miss paces via rate_limiter.py).
# The profiler attributes wall-clock time to each phase and pairs it with the
# cache hit/miss delta so a slow run can be diagnosed as "cold cache" vs "slow
# I/O" vs "CPU". Disabled by default → the phase() context manager is a no-op.

_PROFILE = os.environ.get("PYNIGHTSKY_PROFILE", "").strip().lower() in ("1", "true", "yes", "on")

# Right-sized raster windows (kill switch: PYNIGHTSKY_SMALL_WINDOW=0 restores the
# unconditional 150-mile fetch). See find_nearby's window-sizing comment.
_SMALL_WINDOW = os.environ.get("PYNIGHTSKY_SMALL_WINDOW", "1").strip().lower() in ("1", "true", "yes", "on")
# Pad so every pixel whose assigned distance can be <= radius_miles stays inside
# the fetched window despite read_window's round() snapping at the border.
_SMALL_WINDOW_PAD_MILES = 2.0


class _Profiler:
    """Accumulate per-phase wall-clock timings. Near-zero cost when disabled."""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.timings: list[tuple[str, float]] = []
        self._cache_start = (0, 0)
        if enabled:
            self._cache_start = cache.stats.snapshot()

    @contextlib.contextmanager
    def phase(self, name: str):
        if not self.enabled:
            yield
            return
        h0, m0 = cache.stats.snapshot()
        t0 = time.perf_counter()
        try:
            yield
        finally:
            dt = (time.perf_counter() - t0) * 1000.0
            h1, m1 = cache.stats.snapshot()
            self.timings.append((name, dt))
            log.info("[profile] %-26s %8.1f ms  (cache +%dh/+%dm)",
                     name, dt, h1 - h0, m1 - m0)

    def report(self) -> None:
        if not self.enabled:
            return
        total = sum(dt for _, dt in self.timings)
        h, m = cache.stats.snapshot()
        dh, dm = h - self._cache_start[0], m - self._cache_start[1]
        log.info("[profile] %-26s %8.1f ms  (cache %dh/%dm this call)",
                 "TOTAL (sum of phases)", total, dh, dm)


def _deg_deltas(radius_miles: float, lat: float) -> tuple[float, float]:
    """Convert a mile radius centered on *lat* to (delta_lat_deg, delta_lon_deg)."""
    deg_lat = radius_miles / 69.0
    deg_lon = radius_miles / max(69.0 * math.cos(math.radians(lat)), 0.01)
    return deg_lat, deg_lon


def find_nearby(lat: float, lon: float, radius_miles:int) -> dict | None:
    """
    Search for darker sky areas and nearby light domes within radius_miles of (lat, lon).

    Samples Bortle class on a ring grid, clusters nearby dark spots, then names
    each cluster via Overpass (natural/protected areas) or Nominatim (settlements).

    Returns dict with keys:
      origin_bortle   int
      origin_sqm      float | None
      radius_miles    int
      results         list[dict]  — dark clusters meeting the threshold
      light_domes     list[dict]  — bright city glows visible from the origin
      has_dark_sky    bool
      best_available  dict | None — nearest/darkest raw point when threshold not met
                      (always None for US origins, which only get drivable places)

    Each result/dome/best_available entry has:
      name, bortle_class, sqm, distance_miles, direction

    Returns None if light pollution data is unavailable (raster grid unreadable).
    """
    prof = _Profiler(_PROFILE)
    _funnel: dict = {}   # candidate counts per stage (logged at end when profiling)

    # ── Window sizing ─────────────────────────────────────────────────────────
    # Both S3 reads are submitted immediately so they run concurrently with
    # origin_lookup (a DynamoDB call that otherwise blocked their start).  The
    # window only needs 150 miles for light-dome detection, which is skipped for
    # origins at Bortle >= 8 — but origin_bortle isn't known until origin_lookup
    # resolves.  Rather than always paying the 150-mile fetch (~6x the area of a
    # 60-mile search), fetch radius_miles now, and issue a VIIRS-only 150-mile
    # fetch later only if the origin turns out dark (see the dome-fetch submit
    # below).  Extraction masks to radius_miles internally, and dome detection is
    # the sole consumer of the outer band — VIIRS only, so the big Falchi window
    # is never needed on the two-step path.  A peek at the in-process bortle
    # cache (never DynamoDB — that RTT is what the overlap hides) picks the
    # right single fetch when the origin is already known; on the known-dark
    # peek hit below, that single fetch still pulls Falchi at the full 150
    # miles too (simpler than tracking per-dataset bounds) even though
    # extraction only needs radius_miles of it — a known, accepted waste on an
    # already-warm, already-fast repeat-origin path.
    dome_search_radius = max(radius_miles, 150)
    _peek = _bortle_mem_cache.get((round(lat, 2), round(lon, 2)))
    _peek_bortle = _peek.get("bortle_class") if _peek else None

    if not _SMALL_WINDOW or radius_miles >= 150:
        _fetch_radius, _two_step = dome_search_radius, False   # legacy-size window
    elif _peek_bortle is not None and _peek_bortle >= 8:
        _fetch_radius, _two_step = radius_miles + _SMALL_WINDOW_PAD_MILES, False
    elif _peek is not None:
        # Known dark (or bortle None → `or 5` below → dome search runs): one big fetch.
        _fetch_radius, _two_step = dome_search_radius, False
    else:
        _fetch_radius, _two_step = radius_miles + _SMALL_WINDOW_PAD_MILES, True

    _deg_lat, _deg_lon = _deg_deltas(_fetch_radius, lat)
    _min_lat, _max_lat = lat - _deg_lat, lat + _deg_lat
    _min_lon, _max_lon = lon - _deg_lon, lon + _deg_lon

    # 3rd worker keeps the conditional dome fetch from queueing behind the small reads.
    _raster_ex = ThreadPoolExecutor(max_workers=3 if _two_step else 2)
    _viirs_fut  = _raster_ex.submit(
        _load_raster_window, "viirs",  _min_lat, _max_lat, _min_lon, _max_lon)
    _falchi_fut = _raster_ex.submit(
        _load_raster_window, "falchi", _min_lat, _max_lat, _min_lon, _max_lon)

    with prof.phase("origin lookup"):
        origin_info = lookup(lat, lon)
    if origin_info is None:
        _raster_ex.shutdown(wait=False)   # abandon in-flight reads on early exit
        return None

    origin_bortle = origin_info.get("bortle_class") or 5
    origin_sqm    = origin_info.get("sqm")

    dark_threshold = _dark_threshold(origin_bortle)

    # ── Conditional dome-window fetch ─────────────────────────────────────────
    # A dome must be >= origin+2 Bortle and the brightest blob is B9, so for a
    # Bortle 8-9 origin no dome can qualify and the 150-mile band is never read
    # — that part of the gate is mathematically free, zero information loss.
    # Bortle 7 is skipped too, but that's a deliberate trade-off, not a free
    # lunch: 7 does surface real qualifying domes (validated on 10 real bortle
    # 6/7 origins, all hit the full 20-candidate naming cap). Cut anyway — at
    # Bortle 7 the horizon is already washed out by skyglow, so a named dome
    # warning doesn't meaningfully change an already-degraded observing plan.
    # Affects ~20.5% of real searches; ~18% additional cut to ReverseGeocode
    # call volume on its own (~38% combined with the directional dedup above).
    # When we fetched small and the origin turns out dark, submit the VIIRS-only
    # 150-mile read now — it overlaps the small-window join, POI index load,
    # precompute, extraction and clustering, and is joined just before dome
    # detection.  Same bounds formula as the legacy window, so the dome array is
    # bit-identical to the always-big path.
    _dome_search = origin_bortle <= 6
    _dome_fut = None
    _dome_bounds = (_min_lat, _max_lat, _min_lon, _max_lon)
    # Near radius_miles ~= 148-149, _fetch_radius (radius_miles + pad) can already
    # reach or exceed dome_search_radius (150) — the small window already covers
    # the dome band, so skip the second fetch rather than re-reading a subset (or
    # the exact same bytes) of what's already in hand.
    if _two_step and _dome_search and dome_search_radius > _fetch_radius:
        _ddlat, _ddlon = _deg_deltas(dome_search_radius, lat)
        _dome_bounds = (lat - _ddlat, lat + _ddlat, lon - _ddlon, lon + _ddlon)
        _dome_fut = _raster_ex.submit(_load_raster_window, "viirs", *_dome_bounds)

    # ── Collect raster futures ────────────────────────────────────────────────
    # Falchi is naturally coarser than VIIRS so we align shapes after both reads.
    # The profiled time here is max(0, raster_time − origin_lookup_time) — any
    # overlap with origin_lookup is no longer on the critical path.
    with prof.phase("raster window reads"):
        viirs_arr  = _viirs_fut.result()
        falchi_arr = _falchi_fut.result()
        # No further submits; doesn't cancel or block the in-flight dome fetch.
        _raster_ex.shutdown(wait=False)
        if viirs_arr is not None and falchi_arr is not None \
                and falchi_arr.shape != viirs_arr.shape:
            falchi_arr = _resample_to_shape(falchi_arr, viirs_arr.shape)

    # This stretch (POI load through cluster/band-select) runs while the
    # conditional dome fetch (_dome_fut) may still be in flight on _raster_ex —
    # that overlap is the whole point of the two-step design. But if anything
    # here raises, we'd otherwise return without ever joining that future,
    # leaving its worker thread orphaned (a non-daemon ThreadPoolExecutor
    # thread that could survive into a later Lambda container reuse). The
    # except clause forces the join only on that error path, so the happy
    # path's overlap and its "dome window read (join)" profiling are untouched.
    try:
        # Routable OSM POI index (US searches only; prewarmed on the worker). When a POI
        # falls on a dark pixel the extractor returns POIs (reachable, pre-named) instead of
        # raw wilderness pixels — see _extract_dark_sky_candidates / _extract_poi_candidates.
        with prof.phase("poi index load"):
            _poi_index = _load_poi_h3_index() if _is_in_us(lat, lon) else None

        # ── Shared array pre-computation ──────────────────────────────────────
        # Meshgrid, land mask, and VIIRS→SQM are each needed by both
        # _extract_dark_sky_candidates and _find_light_domes_from_array.  Computing
        # them once here and passing them in eliminates one meshgrid, one
        # _glm.is_land(), and one np.log10() call across the two phases.
        import numpy as _np
        _lat_grid = _lon_grid = _land_mask = _viirs_sqm_arr = None
        if viirs_arr is not None and viirs_arr.size > 0:
            _rows, _cols = viirs_arr.shape
            _lat_grid, _lon_grid = _window_pixel_grid(
                "viirs", _min_lat, _max_lat, _min_lon, _max_lon, _rows, _cols)
            if _HAS_GLM:
                _mod = _land_mask_mod()
                if _mod is not None:
                    _land_mask = _mod.is_land(_lat_grid, _lon_grid)
            _viirs_sqm_arr = _np.where(
                viirs_arr > 0,
                21.7 - 2.5 * _np.log10(viirs_arr + 0.6),
                _np.nan,
            )

        # ── Dark-sky candidates (pure numpy, no scipy required) ───────────────
        def _extract(threshold: int, **kwargs) -> list:
            return _extract_dark_sky_candidates(
                viirs_arr, falchi_arr,
                _min_lat, _max_lat, _min_lon, _max_lon,
                lat, lon, radius_miles, threshold,
                lat_grid=_lat_grid, lon_grid=_lon_grid,
                land_mask=_land_mask, viirs_sqm_arr=_viirs_sqm_arr, **kwargs,
            )

        # Results are places to drive to. In the US that means POIs only: dark enough spots
        # first, then slightly brighter spots, then sights, then nothing. Raw pixels are for
        # searches the US-only POI index can't serve.
        _origin_settlement: "str | None" = None
        _origin_named = False
        _allow_raw = True
        with prof.phase("extract dark candidates"):
            dark_candidates = _extract(
                dark_threshold, poi_index=_poi_index, raw_fallback=_poi_index is None)
            if _poi_index is not None:
                _padus = _load_padus_h3_index()

                def _spots(candidates: list) -> list:
                    """The spots among candidates, or [] if they are all on closed land."""
                    spots = [c for c in candidates if c["poi_type"] in _SPOT_TYPES]
                    return [] if all(_on_restricted_land(c, _padus) for c in spots) else spots

                spots = _spots(dark_candidates)
                if not spots:
                    _origin_settlement, _origin_named = _settlement(lat, lon), True
                    _allow_raw = not _is_us_settlement(_origin_settlement)
                    if not _allow_raw and origin_bortle > _FALLBACK_POI_BORTLE:
                        spots = _spots(_extract(_FALLBACK_POI_BORTLE, poi_index=_poi_index,
                                                raw_fallback=False))
                dark_candidates = spots or dark_candidates
                if not dark_candidates and _allow_raw:
                    dark_candidates = _extract(dark_threshold)
        _funnel["extract_raw"] = len(dark_candidates)
        _funnel["poi_first"] = bool(dark_candidates) and bool(dark_candidates[0].get("is_poi"))

        # all_darker: any pixel darker than origin — used only for best_available
        # when no proper dark clusters are found.  Computed lazily to avoid
        # the second numpy pass on the common case where dark_candidates is non-empty.
        all_darker: list = []

        _MAX_DARK_CANDIDATES = 60    # post-cluster cap (total, spread across distance bands)
        _MAX_RESULTS = 10    # max dark-sky areas to name and display
        _MAX_DOMES   = 10    # max light domes to name and display
        _N_BANDS     = 6     # distance bands used in both extract and cluster selection

        # Calculate priority: Bortle 1/2 are "MUST HAVES" (boosted), 3+ are distance-based
        with prof.phase("cluster + band select"):
            for pt in dark_candidates:
                if pt["bortle_class"] <= 2:
                    pt["priority_score"] = pt["distance_miles"] * (radius_miles * 0.25)
                else:
                    pt["priority_score"] = pt["distance_miles"]

            dark_candidates.sort(key=lambda p: p["priority_score"])

            # Cluster spatially (pure CPU) to collapse adjacent pixels into geographic areas.
            # Then select clusters via stratified distance sampling: take up to _PER_BAND
            # clusters per distance band (darkest/nearest first within each band).
            # Without stratification, a nearest-first cap silently drops all distant
            # dark areas when the entire search radius is one Bortle class (e.g. Bortle 1).
            _per_band    = max(1, _MAX_DARK_CANDIDATES // _N_BANDS)
            _band_width  = radius_miles / _N_BANDS
            all_clusters = _cluster_points(dark_candidates, merge_miles=1) if dark_candidates else []
            _funnel["clusters"] = len(all_clusters)
            selected: list = []
            for _band in range(_N_BANDS):
                _lo, _hi = _band * _band_width, (_band + 1) * _band_width
                _band_clusters = sorted(
                    [c for c in all_clusters if _lo <= c["distance_miles"] < _hi],
                    key=lambda c: (c["bortle_class"], c["distance_miles"]),
                )[:_per_band]
                selected.extend(_band_clusters)
            dark_candidates = sorted(selected, key=lambda c: (c["bortle_class"], c["distance_miles"]))
            _funnel["band_selected"] = len(dark_candidates)
    except Exception:
        if _dome_fut is not None:
            _raster_ex.shutdown(wait=True)
        raise

    # ── Light dome candidates (numpy blob detection on the dome window) ───────
    # A dome must be brighter than the origin by >=2 Bortle classes (dbortle >
    # origin_bortle and >= min(origin_bortle+2, 10)). The brightest possible blob is
    # Bortle 9, so for an origin already at Bortle 8-9 no dome can ever qualify —
    # skip detection AND naming entirely (output is unchanged: it was always empty).
    # On the two-step path the 150-mile VIIRS window arrives via _dome_fut, over
    # different bounds than the shared precompute above — its grid is rebuilt
    # here (not left to _find_light_domes_from_array's standalone fallback) so
    # it stays anchored to the raster's fixed absolute grid rather than these
    # bigger bounds' own span; see _window_pixel_grid. If that fetch failed,
    # domes degrade to [] — the dark-sky results themselves are unaffected.
    dome_viirs_arr = viirs_arr
    _dome_grids = dict(lat_grid=_lat_grid, lon_grid=_lon_grid,
                       land_mask=_land_mask, viirs_sqm_arr=_viirs_sqm_arr)
    if _dome_fut is not None:
        with prof.phase("dome window read (join)"):
            dome_viirs_arr = _dome_fut.result()
        _dome_lat_grid = _dome_lon_grid = None
        if dome_viirs_arr is not None and dome_viirs_arr.size > 0:
            _dome_lat_grid, _dome_lon_grid = _window_pixel_grid(
                "viirs", *_dome_bounds, *dome_viirs_arr.shape)
        _dome_grids = dict(lat_grid=_dome_lat_grid, lon_grid=_dome_lon_grid,
                           land_mask=None, viirs_sqm_arr=None)
    dome_clusters = []
    _funnel["domes_raw"] = 0
    with prof.phase("light dome detection"):
        if dome_viirs_arr is not None and _dome_search:
            raw_domes = _find_light_domes_from_array(
                dome_viirs_arr, *_dome_bounds,
                tier_min_bortle=8,
                **_dome_grids,
            )
            _funnel["domes_raw"] = len(raw_domes)
            for dlat, dlon, dbortle in raw_domes:
                dist  = _haversine_miles(lat, lon, dlat, dlon)
                if dist < 5:
                    continue
                if dbortle > origin_bortle and dbortle >= min(origin_bortle + 2, 10):
                    dome_clusters.append({
                        "lat":            dlat,
                        "lon":            dlon,
                        "bortle_class":   dbortle,
                        "sqm":            None,
                        "distance_miles": round(dist, 1),
                        "direction":      _bearing_label(lat, lon, dlat, dlon),
                        "name":           None,
                        "is_poi":         False,   # domes are warnings, never destinations
                        "poi_type":       None,
                    })

    _funnel["domes_pass_filter"] = len(dome_clusters)
    # Take 2× the display limit so dedup has buffer to fill _MAX_DOMES unique names.
    dome_clusters = sorted(dome_clusters, key=lambda p: (-p["bortle_class"], p["distance_miles"]))[:_MAX_DOMES * 2]

    # Directional pre-dedup, before paying for _settlement() naming below —
    # see _dedup_domes_by_direction.
    dome_clusters = _dedup_domes_by_direction(dome_clusters)
    _funnel["domes_directional"] = len(dome_clusters)

    # ── Naming ─────────────────────────────────────────────────────────────
    _OVERPASS_JOIN_TIMEOUT_S = 15.0
    _use_overpass = (ports.get_backend()._name != "aws")

    best_available = None
    best_candidate = None
    with prof.phase("best-available numpy pass"):
        if not dark_candidates and origin_bortle > 1 and _allow_raw:
            # Lazy: only run the second numpy pass when there are no proper dark clusters.
            # Uses a looser threshold (anything darker than origin) to find a fallback.
            all_darker = _extract(origin_bortle - 1)
        if all_darker:
            best_candidate = sorted(
                all_darker, key=lambda p: (p["bortle_class"], p["distance_miles"])
            )[0]

    # Resolve the origin's settlement name so it can be excluded from results —
    # there is no point surfacing a dark candidate named after the city you're in.
    # Also exclude the county's principal city (e.g. "Los Angeles, CA" when searching
    # from Culver City), populated as a free side-effect of _nominatim_settlement().
    with prof.phase("origin settlement"):
        if not _origin_named:
            _origin_settlement = _settlement(lat, lon)
        _exclude: set[str] = set()
        if _origin_settlement and _origin_settlement != _OVER_WATER:
            _exclude.add(_origin_settlement)
            # Add sub-region/county-derived city to catch mismatches where the origin
            # reverse-geocodes to a different granularity than nearby candidates.
            # _settlement() side-populates nominatim_county|... for both backends.
            _county_city = _get_nominatim_county_city(lat, lon)
            if _county_city:
                _exclude.add(_county_city)

    # Load PAD-US H3 index once per search (US searches only — PAD-US is US-only data).
    # Candidates are already land-filtered by _extract_dark_sky_candidates(_glm.is_land()),
    # so the PAD-US check here is the first spatial tier, not a water filter.
    with prof.phase("padus index load"):
        _padus_index = _load_padus_h3_index() if _is_in_us(lat, lon) else None

    # Fetch Overpass natural areas in background while dome naming runs.
    # One network call covers the entire search radius; all cluster matching
    # is then done locally with no further API calls for areas it covers.
    natural_areas: list = []
    if _use_overpass:
        def _fetch_areas():
            natural_areas.extend(
                _overpass_natural_areas_in_radius(lat, lon, radius_miles)
            )
        areas_thread = threading.Thread(target=_fetch_areas, daemon=True)
        areas_thread.start()

    # Name light domes. AWS Location has no per-second policy, so geocode them
    # concurrently (like _lazy_batch_settlements); public Nominatim (local
    # backend) stays serial per its usage policy. Names/order are unchanged.
    with prof.phase("dome naming (geocode)"):
        if dome_clusters:
            if ports.get_backend()._name == "aws" and len(dome_clusters) > 1:
                workers = min(_GEOCODE_MAX_WORKERS, len(dome_clusters))
                with ThreadPoolExecutor(max_workers=workers) as _ex:
                    _names = list(_ex.map(
                        lambda d: _settlement(d["lat"], d["lon"]), dome_clusters))
            else:
                _names = [_settlement(d["lat"], d["lon"]) for d in dome_clusters]
            for dome, _nm in zip(dome_clusters, _names):
                dome["name"] = _nm or f"{dome['lat']:.2f}°, {dome['lon']:.2f}°"

        # Deduplicate by name; list is sorted by (bortle desc, distance asc) so we keep
        # the nearest occurrence of each city name.
        _seen_dome_names: set[str] = set()
        _deduped_domes: list = []
        for dome in dome_clusters:
            if dome["name"] not in _seen_dome_names:
                _seen_dome_names.add(dome["name"])
                _deduped_domes.append(dome)
        dome_clusters = _deduped_domes[:_MAX_DOMES]
        _funnel["domes_final"] = len(dome_clusters)

    if _use_overpass:
        with prof.phase("overpass join (net)"):
            areas_thread.join(timeout=_OVERPASS_JOIN_TIMEOUT_S)
            if areas_thread.is_alive():
                log.warning("Overpass join timed out after %ss; falling back to geocoding only",
                            _OVERPASS_JOIN_TIMEOUT_S)

    # 1. Name the best_candidate separately if it exists
    if best_candidate:
        with prof.phase("best-candidate naming"):
            name = _best_area_name_for_cluster(best_candidate["lat"], best_candidate["lon"], natural_areas) or \
                   _settlement(best_candidate["lat"], best_candidate["lon"])
            best_candidate["name"] = None if name == _OVER_WATER else (name or f"{best_candidate['lat']:.2f}°, {best_candidate['lon']:.2f}°")
            if best_candidate["name"] is not None:
                best_available = best_candidate

    # 2. JIT: geocode and deduplicate dark candidates, stop at _MAX_RESULTS
    # Pass natural_areas=None (not []) when Overpass is disabled so the Tier 2 discard
    # gate is bypassed — an empty list would incorrectly discard all non-PAD-US candidates
    # on the AWS backend where Overpass is not used.
    with prof.phase("jit geocode candidates"):
        dark_clusters = _jit_geocode_candidates(
            dark_candidates, _MAX_RESULTS,
            natural_areas if _use_overpass else None,
            padus_index=_padus_index,
            exclude=_exclude,
        )

    if best_candidate is not None:
        best_available = best_candidate

    # Drive-time annotation (AWS backend only; operator-disableable — see feature_flags.py)
    with prof.phase("drive times (aws)"):
        needs_drive = dark_clusters + ([best_available] if best_available else [])
        if ports.get_backend()._name == "aws" and _ff.enabled("routing"):
            _aws_drive_times(lat, lon, needs_drive)

            # Sky quality first; drive time is only a tie-breaker for identical bortle_class
            needs_drive.sort(key=lambda c: (
                c["bortle_class"],
                c["drive_minutes"] if c["drive_minutes"] is not None else 999,
            ))
            # Re-assign back to dark_clusters (excluding the best_available)
            dark_clusters = needs_drive[:len(dark_clusters)]
        else:
            # Local backend, or routing disabled: keep the distance-based sort and
            # return results without drive-time fields rather than failing the search.
            for c in needs_drive:
                c["drive_minutes"] = None
                c["drive_miles"] = None
                # No route to read a ferry leg from: the index knows which places need one.
                c["warnings"] = ["Car ferry"] if c.get("ferry") else []
                c["tail_miles"] = None

    for c in needs_drive:
        if c.get("gated"):
            c["warnings"] = [*(c["warnings"] or []), "Gated road"]

    _funnel["results_final"] = len(dark_clusters)
    _funnel["best_available"] = best_available is not None
    if prof.enabled:
        # One structured line per call: the candidate funnel + every surfaced
        # coordinate, for the profiling harness to capture and save.
        _funnel["origin"] = {"lat": round(lat, 5), "lon": round(lon, 5),
                             "radius_mi": radius_miles,
                             "bortle": origin_bortle, "sqm": origin_sqm}
        _funnel["results"] = [
            {"name": c.get("name"), "bortle": c["bortle_class"], "sqm": c.get("sqm"),
             "dist_mi": c["distance_miles"], "dir": c["direction"],
             "lat": round(c["lat"], 5), "lon": round(c["lon"], 5),
             "drive_min": c.get("drive_minutes"),
             "is_poi": c.get("is_poi"), "poi_type": c.get("poi_type")}
            for c in dark_clusters
        ]
        _funnel["domes"] = [
            {"name": d.get("name"), "bortle": d["bortle_class"],
             "dist_mi": d["distance_miles"], "dir": d["direction"],
             "lat": round(d["lat"], 5), "lon": round(d["lon"], 5)}
            for d in dome_clusters
        ]
        if best_available:
            _funnel["best"] = {
                "name": best_available.get("name"), "bortle": best_available["bortle_class"],
                "dist_mi": best_available["distance_miles"],
                "lat": round(best_available["lat"], 5), "lon": round(best_available["lon"], 5)}
        log.info("[funnel] %s", json.dumps(_funnel))

    prof.report()

    # --- CHANGED: has_dark_sky logic ---
    return {
        "origin_bortle":  origin_bortle,
        "origin_sqm":     origin_sqm,
        "radius_miles":   radius_miles,
        "results":        dark_clusters,
        "light_domes":    dome_clusters,
        "has_dark_sky":   origin_bortle <= 3 or any(c["bortle_class"] <= 3 for c in dark_clusters),
        "best_available": best_available,
    }
