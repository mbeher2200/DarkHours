"""Tests for the meteor shower ZHR decay model and peak-time helpers in targets.py."""

from datetime import date, datetime, timedelta, timezone

import pytest

from darkhours.targets import (
    _days_from_peak,
    _gate_half_window_days,
    _meteor_shower_note,
    _peak_datetime,
    _solar_longitude_time,
    active_meteor_showers,
    effective_zhr,
    load_targets,
    meaningful_activity_half_window,
    night_midpoint,
    visible_targets,
)


def _shower(name, **overrides):
    base = {
        "name": name,
        "type": "meteor_shower",
        "radiant_ra": "00h 00m 00s",
        "radiant_dec": "+00° 00' 00\"",
        "peak_solar_longitude": 140.0,
        "active_window_days": 14,
        "peak_zhr": 100,
        "b_rise": 0.1,
        "b_decline": 0.1,
    }
    base.update(overrides)
    return base


SHOWERS = {e["name"]: e for e in load_targets() if e["type"] == "meteor_shower"}

MOAB, LONDON, TOKYO = -109.55, -0.13, 139.69


def _night(evening, lon=MOAB):
    """Mean solar midnight (UTC) of the night that starts on `evening` at `lon`."""
    midnight = datetime(evening.year, evening.month, evening.day, tzinfo=timezone.utc)
    return midnight + timedelta(days=1, hours=-lon / 15)


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# effective_zhr
# ---------------------------------------------------------------------------

def test_effective_zhr_exact_at_peak():
    assert effective_zhr(100, 0, 0.1, 0.2) == 100


def test_effective_zhr_monotonic_decay_both_sides():
    vals_before = [effective_zhr(100, -t, 0.1, 0.2) for t in (0, 1, 2, 5)]
    vals_after  = [effective_zhr(100, t, 0.1, 0.2) for t in (0, 1, 2, 5)]
    assert vals_before == sorted(vals_before, reverse=True)
    assert vals_after == sorted(vals_after, reverse=True)


def test_effective_zhr_asymmetric_sides_differ():
    # Same |t|, different b_rise/b_decline → different decayed values.
    before = effective_zhr(100, -3, 0.1, 0.5)
    after  = effective_zhr(100, 3, 0.1, 0.5)
    assert before != after
    assert before > after  # shallower b_rise decays slower


def test_effective_zhr_zero_peak_zhr():
    assert effective_zhr(0, 3, 0.1, 0.1) == 0.0
    assert effective_zhr(-5, 3, 0.1, 0.1) == 0.0


# ---------------------------------------------------------------------------
# Peak time from solar longitude
# ---------------------------------------------------------------------------

# Times from the IMO 2027 Meteor Shower Calendar. IMO rounds some to the hour
# and gives only a date for some showers. Its Eta Aquariid hour (09h) does not match
# its own longitude in 2027 (15h), so that shower is checked by date.
@pytest.mark.parametrize("name, expected, tolerance_min", [
    ("Quadrantids",   _utc(2027, 1, 4, 3, 25),  20),
    ("Lyrids",        _utc(2027, 4, 23, 1, 40), 20),
    ("Perseids",      _utc(2027, 8, 13, 8),     60),
    ("Leonids",       _utc(2027, 11, 18, 6),    60),
    ("Geminids",      _utc(2027, 12, 14, 20),   60),
    ("Ursids",        _utc(2027, 12, 23, 4),    60),
])
def test_peak_time_matches_imo_2027(name, expected, tolerance_min):
    peak = _peak_datetime(SHOWERS[name], expected)
    assert abs(peak - expected) <= timedelta(minutes=tolerance_min)


@pytest.mark.parametrize("name, expected", [
    ("Eta Aquariids",    date(2027, 5, 6)),
    ("Delta Aquariids",  date(2027, 7, 31)),
    ("Orionids",         date(2027, 10, 22)),
    ("Southern Taurids", date(2027, 11, 6)),
    ("Northern Taurids", date(2027, 11, 13)),
])
def test_peak_date_matches_imo_2027(name, expected):
    assert _peak_datetime(SHOWERS[name], _night(expected)).date() == expected


@pytest.mark.eph
def test_peak_times_match_ephemeris():
    """The sun formula agrees with Skyfield/de421 at every catalog peak."""
    from skyfield.api import load
    from skyfield.framelib import ecliptic_J2000_frame

    from darkhours.targets import _ephemeris

    eph, ts = _ephemeris(), load.timescale()
    for name, entry in SHOWERS.items():
        target = entry["peak_solar_longitude"]
        for year in range(2024, 2041):
            t = ts.from_datetime(_solar_longitude_time(target, year))
            _, lon, _ = eph["earth"].at(t).observe(eph["sun"]).frame_latlon(ecliptic_J2000_frame)
            error_deg = (lon.degrees - target + 180) % 360 - 180
            assert abs(error_deg) < 0.0125, (name, year, error_deg)  # ~18 minutes


# ---------------------------------------------------------------------------
# Best night
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name, lon, evening", [
    ("Quadrantids", MOAB,   date(2027, 1, 3)),
    ("Quadrantids", LONDON, date(2027, 1, 3)),
    ("Quadrantids", TOKYO,  date(2027, 1, 4)),
    ("Perseids",    MOAB,   date(2027, 8, 12)),
    ("Perseids",    LONDON, date(2027, 8, 12)),
    ("Perseids",    TOKYO,  date(2027, 8, 13)),
    ("Geminids",    MOAB,   date(2027, 12, 14)),
    ("Geminids",    LONDON, date(2027, 12, 14)),
    ("Geminids",    TOKYO,  date(2027, 12, 14)),
])
def test_known_peak_nights_2027(name, lon, evening):
    entry = SHOWERS[name]
    day = timedelta(days=1)
    assert _meteor_shower_note(entry, _night(evening, lon)) == "Peak night"
    assert _meteor_shower_note(entry, _night(evening - day, lon)) == "1 day before peak"
    assert _meteor_shower_note(entry, _night(evening + day, lon)) == "1 day after peak"


@pytest.mark.parametrize("lon", [-155.5, MOAB, -74.0, LONDON, 25.0, 77.0, TOKYO, 151.2])
@pytest.mark.parametrize("name", SHOWERS)
def test_highest_rate_is_on_night_nearest_peak(name, lon):
    entry = SHOWERS[name]
    for year in range(2026, 2031):
        peak = _solar_longitude_time(entry["peak_solar_longitude"], year)
        nights = [_night(peak.date() + timedelta(days=d), lon) for d in range(-4, 5)]
        rates = [
            effective_zhr(entry["peak_zhr"], _days_from_peak(entry, n),
                          entry["b_rise"], entry["b_decline"])
            for n in nights
        ]
        nearest = min(nights, key=lambda n: abs(n - peak))
        assert rates.count(max(rates)) == 1
        assert nights[rates.index(max(rates))] == nearest
        assert max(rates) == entry["peak_zhr"]


def test_year_wraparound_quadrantids():
    qua = SHOWERS["Quadrantids"]
    # The 2027 peak is nearest from late December 2026.
    assert _days_from_peak(qua, _night(date(2026, 12, 30))) == -4
    assert _peak_datetime(qua, _night(date(2026, 12, 30))).year == 2027
    assert _meteor_shower_note(qua, _night(date(2027, 1, 5))) == "2 days after peak"


def test_year_wraparound_ursids():
    # The 2026 peak is still nearest from early January 2027.
    assert _peak_datetime(SHOWERS["Ursids"], _night(date(2027, 1, 1))).year == 2026


@pytest.mark.eph
@pytest.mark.parametrize("lat, lon", [(43.8, 87.6), (38.57, MOAB), (-33.9, 151.2), (64.8, -147.7)])
def test_one_peak_night_with_real_sun_times(lat, lon):
    """Includes Urumqi, where the 2027 Leonid peak falls 12 h from two nights."""
    from darkhours.sky_events import _compute_sky_events, find_event

    for name, entry in SHOWERS.items():
        peak = _solar_longitude_time(entry["peak_solar_longitude"], 2027)
        events = _compute_sky_events(lat, lon, peak.date())
        # A 3-day UTC window around the peak always holds the peak night.
        deltas = [
            _days_from_peak(entry, night_midpoint(e["time"], sunrise, lon))
            for e in events if e["label"] == "Sunset"
            and (sunrise := find_event(events, "Sunrise", after=e["time"]))
        ]
        assert deltas.count(0) == 1, (name, deltas)


@pytest.mark.eph
def test_target_and_active_shower_agree():
    """The geometry path and the fast path report the same night and rate."""
    sunset, sunrise = _utc(2027, 1, 4, 0, 10), _utc(2027, 1, 4, 14, 35)  # Moab, Jan 3
    target = next(t for t in visible_targets(38.57, MOAB, sunset, sunrise, 20.0)
                  if t.name == "Quadrantids")
    shower = next(s for s in active_meteor_showers(night_midpoint(sunset, sunrise, MOAB))
                  if s["name"] == "Quadrantids")
    assert target.note == shower["note"] == "Peak night"
    assert target.zhr_effective == shower["zhr_effective"] == shower["zhr"]


# ---------------------------------------------------------------------------
# meaningful_activity_half_window / _gate_half_window_days
# ---------------------------------------------------------------------------

def test_meaningful_activity_half_window_hand_computed():
    # peak_zhr=120, b=0.3, floor=2 -> log10(60)/0.3 ~= 5.93
    import math
    expected = math.log10(60) / 0.3
    assert meaningful_activity_half_window(120, 0.3, 0.3, floor=2.0) == pytest.approx(expected)


def test_meaningful_activity_half_window_uses_shallower_side():
    # Shallower (smaller) b dominates -> wider window.
    wide = meaningful_activity_half_window(100, 0.05, 0.5, floor=2.0)
    narrow = meaningful_activity_half_window(100, 0.5, 0.5, floor=2.0)
    assert wide > narrow


def test_gate_half_window_uses_max_not_min():
    # Curated window wider than decay-derived -> gate uses curated.
    entry_wide_curated = _shower("A", active_window_days=100, peak_zhr=100, b_rise=0.5, b_decline=0.5)
    assert _gate_half_window_days(entry_wide_curated) == pytest.approx(50.0)

    # Decay-derived wider than curated -> gate uses decay-derived.
    entry_wide_decay = _shower("B", active_window_days=2, peak_zhr=100, b_rise=0.01, b_decline=0.01)
    gate = _gate_half_window_days(entry_wide_decay)
    assert gate > 1.0  # wider than curated half (1.0)


def test_gate_never_narrows_curated_catalog_entries():
    for entry in load_targets():
        if entry.get("type") != "meteor_shower":
            continue
        assert _gate_half_window_days(entry) >= entry["active_window_days"] / 2


# ---------------------------------------------------------------------------
# active_meteor_showers (fast path)
# ---------------------------------------------------------------------------

def test_active_meteor_showers_zhr_effective_never_exceeds_peak():
    showers = active_meteor_showers(_night(date(2026, 8, 12)))
    assert any(s["name"] == "Perseids" for s in showers)
    for s in showers:
        if s["zhr_effective"] is not None:
            assert s["zhr_effective"] <= s["zhr"]


def test_active_meteor_showers_peak_time_utc_is_iso():
    showers = active_meteor_showers(_night(date(2026, 8, 12)))
    per = next(s for s in showers if s["name"] == "Perseids")
    assert per["peak_time_utc"].startswith("2026-08-13T")
    assert datetime.fromisoformat(per["peak_time_utc"]).utcoffset() == timedelta(0)


def test_active_meteor_showers_at_exact_peak_matches_peak_zhr():
    showers = active_meteor_showers(_night(date(2026, 8, 12)))
    per = next(s for s in showers if s["name"] == "Perseids")
    assert per["note"] == "Peak night"
    assert per["zhr_effective"] == per["zhr"]
