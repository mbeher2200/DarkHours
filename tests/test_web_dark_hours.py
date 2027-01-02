"""The report card's dark and clear hours (apps/web/src/darkHours.ts), run under Node."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "apps" / "web" / "src" / "darkHours.ts"
DARK = [["2027-01-03T02:00:00Z", "2027-01-03T06:30:00Z"]]


def _clear(dark, clouds):
    """Clear intervals and hours, with one forecast point an hour from 02:00."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    if tuple(map(int, re.findall(r"\d+", version)[:2])) < (22, 6):
        pytest.skip(f"node {version.strip()} cannot run TypeScript")
    points = [{"time": f"2027-01-03T{2 + i:02d}:00:00Z", "cloud_cover_pct": c} for i, c in enumerate(clouds)]
    script = (f"const m = await import({json.dumps(MODULE.as_uri())});"
              f"const c = m.clearIntervals({json.dumps(dark)}, {json.dumps(points)});"
              "console.log(JSON.stringify([c, c && m.intervalHours(c)]))")
    r = subprocess.run([node, "--experimental-strip-types", "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_cloudy_hours_are_cut_out_and_neighbours_joined():
    spans, hours = _clear(DARK, [0, 50, 51, 10, 20])
    assert [(s[11:16], e[11:16]) for s, e in spans] == [("02:00", "04:00"), ("05:00", "06:30")]
    assert hours == pytest.approx(3.5)


def test_clear_all_night_is_the_dark_hours():
    assert _clear(DARK, [0] * 5)[1] == pytest.approx(4.5)


def test_clouded_out():
    assert _clear(DARK, [90] * 5) == [[], 0]


def test_no_cloud_data_is_not_zero_hours():
    assert _clear(DARK, []) == [None, None]
    assert _clear(DARK, [None, None]) == [None, None]
