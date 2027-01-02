"""PyNightSky HTTP API — a thin JSON layer over the engine.

Wraps predictor.assemble_night() and trip.plan_trip() as FastAPI endpoints,
reusing the same location/timezone resolution the CLI uses. No engine logic
lives here; handlers only resolve inputs, call the engine, and serialize.

Run locally:   uvicorn apps.api.main:app --reload --port 8080
Backend:       PYNIGHTSKY_BACKEND=local (default) or =aws (+ table/bucket env).
"""
# Configure JSON logging before any engine import emits records.
from apps.logging_config import configure as _configure_logging
_configure_logging()

import functools
import logging
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as _Request

from darkhours import cache as _cache
from darkhours import feature_flags as _ff
from darkhours import location as _loc
from darkhours import trip as _trip
from darkhours.predictor import assemble_night

from apps import jobs
from . import share as _share
from .place_label import is_street_address, place_label
from .serializers import night_report_to_dict


# Mangum builds a fresh LifespanCycle inside __call__, so this lifespan runs on EVERY
# invocation rather than once at container init. Without this guard each request spawned a
# thread and re-ran the DynamoDB probe below, an unmemoized GetItem. Set before the thread
# starts, not inside it, so a request arriving mid-warm doesn't spawn a second one.
_prewarm_started = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Pre-warm expensive resources in a daemon thread so the lifespan yields immediately.
    # This cannot reduce @initDuration: under Mangum it runs on the request path, not in
    # Lambda's Init phase. Its only value is overlapping the warm with the first request.
    global _prewarm_started
    if "LAMBDA_TASK_ROOT" in os.environ and not _prewarm_started:
        _prewarm_started = True
        import threading

        def _prewarm() -> None:
            try:
                from darkhours import sky_events as _se
                _se._ephemeris()   # mmap de421.bsp into the process
            except Exception as _e:
                logging.getLogger(__name__).debug("Ephemeris pre-warm failed: %s", _e)
            try:
                from darkhours import ports as _p
                _p.get_backend().cache.get("__warmup__")   # open DynamoDB connection pool
            except Exception as _e:
                logging.getLogger(__name__).debug("Cache pre-warm failed: %s", _e)
            try:
                from darkhours import light_dome as _ld
                _ld.load_lightdome_index()   # mmap/parse the ~MB light-dome H3 index once
            except Exception as _e:
                logging.getLogger(__name__).debug("Light-dome index pre-warm failed: %s", _e)
            try:
                jobs._sqs()   # build the boto3 SQS client off the first enqueue's path
            except Exception as _e:
                logging.getLogger(__name__).debug("SQS pre-warm failed: %s", _e)
            try:
                # Parse timezonefinder's binary data once, here, instead of on the
                # first /night or /calendar to reach this container.
                _loc._timezone_finder()
            except Exception as _e:
                logging.getLogger(__name__).debug("Timezone index pre-warm failed: %s", _e)

        threading.Thread(target=_prewarm, daemon=True).start()
    yield


app = FastAPI(title="DarkHours API", version="0.1.0",
              description="Night-sky quality scoring for astrophotography planning.",
              lifespan=lifespan)

# CORS origins come from env (comma-separated); default is none, so no site can
# read the API cross-origin in a browser. Non-browser clients (curl, server-to-
# server) are unaffected. The SPA origin is added via PYNIGHTSKY_CORS_ORIGINS in M7.
_cors_origins = [o.strip() for o in os.environ.get("PYNIGHTSKY_CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET"],
    allow_headers=["*"],
)

# Structured access log: path, status, duration, Lambda request-id.
_access_log = logging.getLogger("pynightsky.access")

# Per-phase timing for _resolve(), which runs before assemble_night's own timings.
_resolve_log = logging.getLogger(__name__)

class _AccessLog(BaseHTTPMiddleware):
    async def dispatch(self, request: _Request, call_next):
        t0 = time.monotonic()
        response = await call_next(request)
        _access_log.info(
            "request",
            extra={
                "path": request.url.path,
                "query": str(request.url.query),
                "status": response.status_code,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "request_id": request.headers.get("x-amzn-request-id", ""),
            },
        )
        return response

app.add_middleware(_AccessLog)

# ── input bounds (data sanity + abuse/DoS guards) ────────────────────────────
_MIN_DATE = date(1900, 1, 1)        # de421.bsp ephemeris coverage (~1900–2050)
_MAX_DATE = date(2050, 12, 31)
_MAX_NAME_LEN = 200                 # geocode query length cap
_NEARBY_RADIUS_DEFAULT = 60         # /nearby default search radius (miles)
_NEARBY_RADIUS_MAX = 120            # 10 of 11 sample rings; good density up to ~2.5h drive
_MAX_CALENDAR_DAYS = 30              # /calendar range-length cap (mirrors old _MAX_TRIP_DAYS)


# ── health check helpers ──────────────────────────────────────────────────────

_CACHE_CHECK_TTL = 60   # reuse cache round-trip result this long (seconds)
# ts is None until the first real probe, never 0.0: the clock below is wall time,
# but this used to be time.monotonic(), which is uptime-relative. A 0.0 sentinel
# against a monotonic clock means "now - 0.0 < TTL" is true for the whole first
# minute of a host's life, so a cold Lambda container returned the empty result
# below without ever probing the cache — and healthz() reads a missing "status"
# as neither error nor degraded, i.e. reports ok.
_cache_check_state: dict = {"ts": None, "result": {}}


def _check_cache_health() -> dict:
    """Round-trip the active cache backend. For the local backend, also checks disk space.
    Result is cached for _CACHE_CHECK_TTL seconds so rapid health polls don't hammer DynamoDB."""
    # time.time(), not time.monotonic(): the monotonic clock doesn't reliably
    # advance while a Lambda container is frozen between invocations, so a
    # sparsely-invoked container could serve a stale probe far longer than the
    # TTL in real time. Same reasoning as feature_flags._cached_value().
    now = time.time()
    last = _cache_check_state["ts"]
    if last is not None and now - last < _CACHE_CHECK_TTL:
        return _cache_check_state["result"]
    try:
        from darkhours import ports as _p
        from darkhours.cache import _CACHE_DIR
        backend = _p.get_backend()
        cache = backend.cache
        cache.set("__health_probe__", 1, ttl_seconds=120)
        if cache.get("__health_probe__") != 1:
            result: dict = {"status": "error", "backend": backend._name,
                            "detail": "read-back mismatch after set"}
        else:
            result = {"status": "ok", "backend": backend._name}
            if backend._name == "local":
                probe_path = _CACHE_DIR if _CACHE_DIR.exists() else _CACHE_DIR.parent
                disk = shutil.disk_usage(probe_path)
                free_pct = disk.free / disk.total * 100
                result["disk_free_pct"] = round(free_pct, 1)
                if free_pct < 5:
                    result.update(status="error",
                                  detail=f"disk nearly full ({free_pct:.0f}% free)")
                elif free_pct < 15:
                    result.update(status="degraded",
                                  detail=f"low disk space ({free_pct:.0f}% free)")
    except Exception:
        # /healthz is public and unauthenticated — log the real exception server-side
        # (CloudWatch), never echo str(e) back to the caller (could leak internal
        # details, e.g. AWS resource identifiers embedded in a botocore error message).
        logging.getLogger(__name__).exception("Cache health check failed")
        result = {"status": "error", "detail": "cache health check failed"}
    _cache_check_state.update(ts=now, result=result)
    return result


# ── helpers ──────────────────────────────────────────────────────────────────

_GEOCODER_UNAVAILABLE_DETAIL = "Location search is temporarily unavailable. Please try again shortly."


def _geocoder_unavailable(e: RuntimeError) -> HTTPException:
    """502 for a failed geocode/suggest call. The client gets a fixed message; the
    provider's error text goes to the server log only."""
    _resolve_log.warning("Geocoder unavailable: %s", e)
    return HTTPException(502, _GEOCODER_UNAVAILABLE_DETAIL)


def _parse_date(s: str | None, field: str = "date") -> date:
    if not s:
        return datetime.now(timezone.utc).date()
    try:
        d = date.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, f"Invalid {field} {s!r} (expected YYYY-MM-DD).")
    if not (_MIN_DATE <= d <= _MAX_DATE):
        raise HTTPException(
            400, f"{field} {s} is outside the supported ephemeris range "
                 f"{_MIN_DATE.isoformat()}..{_MAX_DATE.isoformat()}.")
    return d


def _resolve(location: str | None, lat: float | None, lon: float | None,
             *, need_display_name: bool = True):
    """Resolve a request's place to (lat, lon, display_name, ZoneInfo).

    For a lat/lon request, `_loc.reverse_geocode` itself checks the local POI/PAD-US
    index before falling back to the network settlement lookup — see its docstring.

    *need_display_name* is False when the caller throws the name away (/night's
    date_only drill-in). Only the raw-coord branch can honour it: for a named
    request the geocode IS how the coordinates are found, so there is nothing to
    skip. The coordinate string it substitutes is the same fallback a point over
    water or an unreachable geocoder already produces.

    Emits one timing line per resolve. assemble_night's own phase timings start
    only after this returns, so resolution was previously unmeasured even though
    it sits on the critical path of every /night and /calendar request. Phases
    that did not run report -1, matching predictor.py's convention.
    """
    _t0 = time.monotonic()
    if location:
        try:
            la, lo, disp, tz_name = _loc.resolve(location)
        except ValueError as e:
            raise HTTPException(404, str(e))      # not found
        except RuntimeError as e:
            raise _geocoder_unavailable(e)        # geocoder unreachable
        _resolve_log.info(
            "resolve timing mode=name | tz=%dms rev=%dms total=%dms",
            -1, -1, round((time.monotonic() - _t0) * 1000),
        )
        return la, lo, disp, ZoneInfo(tz_name)
    if lat is not None and lon is not None:
        try:
            tz = _loc.timezone_for(lat, lon)
        except ValueError as e:
            raise HTTPException(400, str(e))   # e.g. no timezone for the point
        _tz_ms = round((time.monotonic() - _t0) * 1000)
        _t1 = time.monotonic()
        if need_display_name:
            disp = _loc.reverse_geocode(lat, lon) or f"{lat:.4f}°, {lon:.4f}°"
            _rev_ms = round((time.monotonic() - _t1) * 1000)
        else:
            disp = f"{lat:.4f}°, {lon:.4f}°"
            _rev_ms = -1
        _resolve_log.info(
            "resolve timing mode=coords | tz=%dms rev=%dms total=%dms",
            _tz_ms, _rev_ms, round((time.monotonic() - _t0) * 1000),
        )
        return lat, lon, disp, tz
    raise HTTPException(400, "Provide 'location' or both 'lat' and 'lon'.")


# ── endpoints ────────────────────────────────────────────────────────────────

@app.post("/warmup")
async def warmup():
    """EventBridge scheduled warmup ping — keeps one Lambda container alive."""
    return {"warm": True}

@app.get("/healthz")
def healthz():
    """Readiness probe: cache connectivity and observed 3rd-party provider status.

    Provider states reflect real call outcomes — no synthetic outbound probes.
    A provider is absent from the response until the first request has been made.

    HTTP 503 when overall == error; 200 for ok or degraded.
    """
    from darkhours import provider_health as _ph
    checks = {"cache": _check_cache_health(), **_ph.snapshot()}
    statuses = {c.get("status") for c in checks.values()}
    overall = ("error"    if "error"    in statuses else
               "degraded" if "degraded" in statuses else "ok")
    return JSONResponse(
        status_code=503 if overall == "error" else 200,
        content={"status": overall, "checks": checks, "feature_flags": _ff.snapshot()},
    )


_name_saver = ThreadPoolExecutor(max_workers=1, thread_name_prefix="area-name")


def _remember_area(lat: float, lon: float, name: str) -> None:
    try:
        _loc.remember_area(lat, lon, name)
    except Exception as e:
        _resolve_log.warning("Area name not saved: %s", e)


@app.get("/night")
def night(
    location: str | None = Query(None, max_length=_MAX_NAME_LEN),
    lat: float | None = Query(None, ge=-90, le=90),
    lon: float | None = Query(None, ge=-180, le=180),
    date: str | None = Query(None, description="YYYY-MM-DD; default today"),
    weather: bool = True,
    targets: bool = False,
    satellites: bool = False,
    date_only: bool = Query(False, description="Omit location-keyed fields (light_pollution/bortle_score/light_dome) the client already has from a prior full fetch for this location"),
):
    """Single-night report for a location/date (mirrors the CLI single-night path)."""
    # date_only discards display_name below, so don't pay to look it up. Raw coords
    # only: a named request needs the geocode regardless (see _resolve).
    la, lo, disp, tz = _resolve(location, lat, lon, need_display_name=not date_only)
    target = _parse_date(date)
    if not location and not date_only and "°" not in disp:
        # For share links, which never geocode. Runs while the report is computed.
        _name_saver.submit(_remember_area, la, lo, disp)
    try:
        report = assemble_night(
            la, lo, target, tz, display_name=disp,
            fetch_weather=weather, fetch_targets=targets, fetch_satellites=satellites,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))          # e.g. polar day/night: no sunset
    d = night_report_to_dict(report)
    # Strip sections that were not requested — reduces payload 60–95%.
    if not satellites:
        d.pop("sat_passes", None)
        d.pop("starlink_trains", None)
    if not targets:
        d.pop("visible_targets", None)
        d.pop("mw_summary", None)
    if not weather:
        d.pop("weather_points", None)
    if date_only:
        # Location-keyed, not date-keyed — the client already has these from
        # the initial full fetch for this location and doesn't need them again.
        # display_name is included here too; _resolve was told to skip the
        # reverse-geocode/POI-index lookup that would have produced it, so this
        # pop discards a coordinate-string placeholder rather than real work.
        d.pop("light_pollution", None)
        d.pop("bortle_score", None)
        d.pop("light_dome", None)
        d.pop("display_name", None)
    else:
        d["short_name"] = _short_name(disp, tz)
        d["street_address"] = is_street_address(location or "") or is_street_address(disp)
        d["parking"] = _loc.parking_for(la, lo)
    return d


_MAX_SHARE_NAME_LEN = 80            # longest place name drawn on a card


def _short_name(name: str, tz: ZoneInfo | None) -> str:
    printable = "".join(c if c.isprintable() else " " for c in name[:_MAX_NAME_LEN])
    label = place_label(" ".join(printable.split()), tz.key if tz else None)
    return label[:_MAX_SHARE_NAME_LEN]


def _share_params(q: str | None, lat: str | None, lon: str | None, night: str | None):
    """(link params, date) for a share link. A bad value is dropped, never an error,
    because the visitor followed someone else's link."""
    params: dict = {}
    if q and q.strip() and len(q) <= _MAX_NAME_LEN:
        params["q"] = q.strip()
    else:
        try:
            la, lo = float(lat or "x") + 0.0, float(lon or "x") + 0.0
            if -90 <= la <= 90 and -180 <= lo <= 180:
                params.update(lat=str(la), lon=str(lo))
        except ValueError:
            pass
    try:
        day = _parse_date(night) if night else None
    except HTTPException:
        day = None
    if params and day:
        params["date"] = day.isoformat()
    return params, day


def _share_place(params: dict) -> tuple[str | None, ZoneInfo | None, bool]:
    """(place name, timezone, whether the name was saved). Names come only from what
    reports have already saved, so a link starts no geocoding call."""
    if "q" in params:
        saved = _loc.saved_place(params["q"])
        if not saved:
            return None, None, False
        tz = ZoneInfo(saved[1])
        return _short_name(saved[0], tz) or None, tz, True
    if "lat" not in params:
        return None, None, False
    la, lo = float(params["lat"]), float(params["lon"])
    try:
        tz = _loc.timezone_for(la, lo)
    except ValueError:
        tz = None
    name = _loc.saved_area(la, lo)
    return (_short_name(name, tz) if name else f"{la:.2f}°, {lo:.2f}°"), tz, bool(name)


def _share_headers(named: bool) -> dict:
    # Short without a saved name: the report that saves it may still be loading.
    return {"Cache-Control": f"public, max-age={3600 if named else 60}"}


@app.api_route("/share", methods=["GET", "HEAD"], response_class=HTMLResponse)
def share(q: str | None = None, lat: str | None = None, lon: str | None = None,
          date: str | None = None, s: str | None = None):
    """Link-preview page for one shared night; opens the app."""
    params, day = _share_params(q, lat, lon, date)
    place, tz, named = None, None, False
    if _ff.enabled("share_previews"):
        place, tz, named = _share_place(params)
    body = _share.render(place=place, tz=tz, params=params, night=day,
                         snap=_share.parse_snapshot(s))
    return HTMLResponse(body, headers=_share_headers(named))


@app.api_route("/share-card.jpg", methods=["GET", "HEAD"], response_class=Response)
def share_card(q: str | None = None, lat: str | None = None, lon: str | None = None,
               date: str | None = None, s: str | None = None):
    """The picture in that page's link preview."""
    params, day = _share_params(q, lat, lon, date)
    place, tz, named = None, None, False
    if _ff.enabled("share_previews"):
        place, tz, named = _share_place(params)
    if place is None:
        return RedirectResponse("/og.jpg", headers=_share_headers(False))
    return Response(_share.card(place=place, tz=tz, night=day, snap=_share.parse_snapshot(s)),
                    media_type="image/jpeg", headers=_share_headers(named))


_SUGGEST_CACHE_TTL_SECONDS = 6 * 3600   # a few hours: prefixes churn slowly, not never


@functools.lru_cache(maxsize=512)
def _suggest_cached(q: str) -> list:
    """Two-tier cache for typeahead suggestions, fastest first:

    1. In-process LRU (this container only, no I/O) — avoids repeated round-trips
       for the same prefix within one warm Lambda container's lifetime.
    2. Shared cache (DynamoDB on aws, survives cold containers and is shared
       across concurrent Lambdas) — avoids re-issuing a live Suggest call for a
       popular prefix just because a *different* container or a cold start hit
       it first. Keyed by the raw query string, a few hours' TTL.

    Only reached on an in-process miss, so the shared-cache round-trip happens
    at most once per query per warm container, not per keystroke.
    """
    key = f"suggest|{q}"
    cached = _cache.get(key)
    if cached is not None:
        return cached
    result = _loc.suggest(q)
    _cache.set(key, result, ttl_seconds=_SUGGEST_CACHE_TTL_SECONDS)
    return result


@app.get("/suggest")
def suggest(q: str = Query(..., min_length=1, max_length=_MAX_NAME_LEN)):
    """Typeahead place suggestions for the search box (autocomplete).

    Returns {"suggestions": [str, ...]} — display strings the client feeds back
    to /night as `location=` when one is picked. Best-effort: an empty list is a
    valid response when nothing matches.
    """
    try:
        return {"suggestions": _suggest_cached(q)}
    except RuntimeError as e:
        raise _geocoder_unavailable(e)   # geocoder unreachable


def _accepted(job_id: str) -> JSONResponse:
    """202 with the job id + where to poll for the result."""
    return JSONResponse(
        status_code=202,
        content={"job_id": job_id, "status": "pending", "poll": f"/jobs/{job_id}"},
    )


def _feature_unavailable(name: str) -> HTTPException:
    """503 for an operator-disabled job type (darkhours/feature_flags.py) — checked before
    any resolution work or job submission, so a disabled feature costs nothing. Raised as an
    HTTPException (not a raw JSONResponse) so the body is {"detail": ...} — the shape every
    other error response here already uses, and the only shape the frontend's error parsing
    (apps/web/src/api.ts) reads; a differently-shaped body would render as a generic fallback
    message instead of this one."""
    return HTTPException(
        status_code=503,
        detail=f"'{name}' is temporarily unavailable. Please try again shortly.",
        headers={"Retry-After": "60"},
    )


@app.get("/nearby")
def nearby(
    location: str | None = Query(None, max_length=_MAX_NAME_LEN),
    lat: float | None = Query(None, ge=-90, le=90),
    lon: float | None = Query(None, ge=-180, le=180),
    radius: int = Query(_NEARBY_RADIUS_DEFAULT, ge=5, le=_NEARBY_RADIUS_MAX,
                        description="Search radius in miles (5–150)"),
):
    """Submit a nearby dark-sky search → 202 + job_id (poll /jobs/{id})."""
    if not _ff.enabled("nearby_search"):
        raise _feature_unavailable("nearby_search")
    # Only resolve what the job actually uses (lat/lon). The display name and
    # timezone that _resolve() also computes are discarded here, and the worker
    # reverse-geocodes the origin itself — so for raw coordinates (the web UI's
    # path) we skip the wasted timezone lookup + networked reverse-geocode.
    if location:
        la, lo, _disp, _tz = _resolve(location, None, None)   # name → coords (still needed)
    elif lat is not None and lon is not None:
        la, lo = lat, lon
    else:
        raise HTTPException(400, "Provide 'location' or both 'lat' and 'lon'.")
    job_id = jobs.submit({"type": "nearby", "lat": la, "lon": lo, "radius_miles": radius})
    return _accepted(job_id)


@app.get("/calendar")
def calendar_view(
    location: str | None = Query(None, max_length=_MAX_NAME_LEN),
    lat: float | None = Query(None, ge=-90, le=90),
    lon: float | None = Query(None, ge=-180, le=180),
    start: str | None = Query(None, description="YYYY-MM-DD; default today"),
    days: int = Query(7, ge=1, le=_MAX_CALENDAR_DAYS, description="Range length in days"),
):
    """Submit a multi-night outlook job for one location → 202 + job_id (poll /jobs/{id}).

    Weather is only included in a night's score within trip._FORECAST_DAYS (the same
    Open-Meteo forecast window used everywhere else) of today; nights further out
    score on astronomical factors alone.
    """
    if not _ff.enabled("trip_builder"):
        raise _feature_unavailable("trip_builder")
    la, lo, disp, tz = _resolve(location, lat, lon)
    s = _parse_date(start, "start")
    e = s + timedelta(days=days - 1)
    if e > _MAX_DATE:
        raise HTTPException(400, f"end date {e} is outside the supported ephemeris range.")
    loc_dict = {"lat": la, "lon": lo, "display_name": disp, "tz_name": str(tz)}
    job_id = jobs.submit({
        "type": "calendar", "locs": [loc_dict],
        "start": s.isoformat(), "end": e.isoformat(),
        "weather": True, "weather_horizon_days": _trip._FORECAST_DAYS,
    })
    return _accepted(job_id)


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    """Poll a submitted job. 404 until/unless it exists; otherwise the record:
    {status: pending|done|error, result?/error?}. `result` is the TripReport dict
    the synchronous endpoints used to return."""
    rec = jobs.get(job_id)
    if rec is None:
        raise HTTPException(404, f"Unknown or expired job {job_id!r}.")
    return rec
