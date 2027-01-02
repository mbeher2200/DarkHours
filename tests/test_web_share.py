"""The SPA's share links and text (apps/web/src/shareRules.ts).

Runs the TypeScript module under Node's type stripping and skips where Node is
missing or older than 22.6.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

MODULE = Path(__file__).resolve().parents[1] / "apps" / "web" / "src" / "shareRules.ts"
NIGHT = {"query": {"location": "Zion National Park"}, "origin": "https://darkhours.app",
         "place": "Zion National Park", "date": "2027-01-09", "score": 8.42, "label": "Excellent",
         "weather": 9.4, "moon": 3.2, "waning": True, "dark": 11.2, "bortle": 2, "today": "2027-01-02", "approximate": False,
         "generated": "2026-12-02T04:42:31.5+00:00"}


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    if tuple(map(int, re.findall(r"\d+", version)[:2])) < (22, 6):
        pytest.skip(f"node {version.strip()} cannot run TypeScript")
    script = (f"const m = await import({json.dumps(MODULE.as_uri())});\n"
              f"console.log(JSON.stringify((() => {{ {body} }})()))")
    r = subprocess.run(
        [node, "--experimental-strip-types", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _share(**over):
    url, image, title, text = _run(
        f"const i = {json.dumps({**NIGHT, **over})};"
        "return [m.shareUrl(i), m.shareImageUrl(i), m.shareTitle(i), m.shareText(i)]")
    assert (urlsplit(url).path, urlsplit(image).path) == ("/share", "/share-card.jpg")
    assert urlsplit(url).query == urlsplit(image).query
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}, title, text


def test_place_link_uses_the_night_on_screen():
    params, title, text = _share()
    assert params == {"q": "Zion National Park", "date": "2027-01-09", "s": "8.4_9.4_-3_11.2_2_20261202T0442"}
    assert title == "Zion National Park, Sat, Jan 9: 8.4/10, Excellent | DarkHours"
    assert text.split("\n") == [
        "Zion National Park, Sat, Jan 9", "Night sky score: 8.4/10, Excellent",
        "Moon 3% lit, 11h 12m moonless and clear, Bortle 2", "From DarkHours, the night sky planner"]


def test_no_score_without_weather():
    params, title, text = _share(score=None, weather=None)
    assert params["s"] == "__-3_11.2_2_20261202T0442"
    assert title == "Zion National Park, Sat, Jan 9 | DarkHours"
    assert "score" not in text
    assert "11h 12m moonless, Bortle 2" in text      # no forecast, so not "clear"


def test_no_dark_hours():
    assert "no moonless and clear hours" in _share(dark=0)[2]


def test_the_server_reads_the_link():
    from apps.api.share import parse_snapshot
    s = parse_snapshot(_share()[0]["s"])
    assert (s.score, s.weather, s.moon, s.dark, s.bortle) == (8.4, 9.4, -3, 11.2, 2)
    assert s.generated.isoformat() == "2026-12-02T04:42:00+00:00"
    assert parse_snapshot(_share(score=None, bortle=None)[0]["s"]).score is None


def test_another_year_is_written_out():
    assert _share(date="2028-01-09", score=None)[1] == "Zion National Park, Sun, Jan 9, 2028 | DarkHours"


SPOT = {"lat": 37.29812, "lon": -113.02649}


def test_own_location_is_rounded_and_others_are_not():
    own, _, _ = _share(query=SPOT, approximate=True)
    assert (own["lat"], own["lon"]) == ("37.3", "-113.03")
    exact, _, _ = _share(query=SPOT)
    assert (exact["lat"], exact["lon"]) == ("37.29812", "-113.02649")
    west, _, _ = _share(query={"lat": 51.4779, "lon": -0.0015}, approximate=True)
    assert west["lon"] == "0"


def test_own_location_without_a_name_is_rounded_in_the_message_too():
    out = _run(f"const i = {json.dumps({**NIGHT, 'query': SPOT, 'approximate': True, 'place': '37.2981°, -113.0265°'})};"
               "const u = m.shareUrl(i), t = m.shareTitle(i), x = m.shareText(i);"
               "return [u, m.shareImageUrl(i), t, x, ...m.shareTargets(u, t, x).map(a => a.href)]")
    assert out[3].startswith("37.30°, -113.03°, Sat")
    assert not [o for o in out if re.search(r"37\.29|113\.02", o)]


def _own(body: str):
    return _run("let s = m.addOwnSpot([], 38.57331, -109.54984);" + body)


def test_own_location_survives_later_searches():
    """Another reading, a nearby place with the same town name and many more searches."""
    assert _own("s = m.addOwnSpot(s, 38.57327, -109.54989);"
                "for (let i = 0; i < 40; i++) s = m.addOwnSpot(s, i, i);"
                "return [m.isOwnSpot(s, 38.57331, -109.54984), m.isOwnSpot(s, 38.5734, -109.5499)]") == [True, True]


def test_repeat_readings_do_not_push_an_older_place_out():
    assert _own("for (let i = 0; i < 60; i++) s = m.addOwnSpot(s, 45 + i * 1e-5, -110);"
                "return [s.length, m.isOwnSpot(s, 38.57331, -109.54984)]") == [2, True]


def test_dark_hours_are_sent_in_whole_minutes():
    assert _share(dark=2.1169)[0]["s"] == _share(dark=2.1201)[0]["s"]


@pytest.mark.parametrize("now, expected", [
    ("2027-06-16T09:40:00Z", "2027-06-16"),      # 5:40 AM there, after a 5:25 sunrise
    ("2027-06-16T16:00:00Z", "2027-06-16"), ("2027-06-20T16:00:00Z", "2027-06-20")])
def test_see_tonight_never_reopens_the_finished_night(now, expected):
    assert _run(f"return m.nightAfter('2027-06-15', 'America/New_York', {_at(now)})") == expected


def test_places_away_from_the_visitor_are_not_their_own():
    assert _own("return [m.isOwnSpot(s, 38.6, -109.6), m.isOwnSpot(s), m.isOwnSpot([], 1, 1)]") == [False] * 3


@pytest.mark.parametrize("saved, expected", [
    ("[[1.5,2]]", [[1.5, 2]]), (None, []), ("{}", []), ("oops", []), ('[["a",1],[1],[3,4]]', [[3, 4]])])
def test_saved_own_locations_are_read_safely(saved, expected):
    assert _run(f"return m.parseOwnSpots({json.dumps(saved)})") == expected


def _at(iso: str) -> str:
    return f"Date.parse({json.dumps(iso)})"


GEORGIA = '{date: "2027-01-01", sunrise: "2027-01-02T12:43:00Z", tz_name: "America/New_York"}'


@pytest.mark.parametrize("now, over", [
    ("2027-01-02T03:48:00Z", False),      # 10:48 PM there, already Jan 2 in Tokyo
    ("2027-01-02T12:42:00Z", False), ("2027-01-02T12:44:00Z", True)])
def test_a_night_ends_at_sunrise_where_it_happens(now, over):
    assert _run(f"return m.nightIsOver({GEORGIA}, {_at(now)})") is over


def test_a_night_without_a_sunrise_ends_by_date_there():
    night = GEORGIA.replace('"2027-01-02T12:43:00Z"', "null")
    assert _run(f"return [m.nightIsOver({night}, {_at('2027-01-02T10:00:00Z')}),"
                f" m.nightIsOver({night}, {_at('2027-01-02T12:00:00Z')})]") == [False, True]


def test_tonight_is_the_date_at_the_place():
    assert _run(f"return ['Asia/Tokyo', 'America/New_York', 'Pacific/Honolulu']"
                f".map(z => m.tonightAt(z, {_at('2027-01-02T03:48:00Z')}))") == ["2027-01-02", "2027-01-01", "2027-01-01"]


def test_targets_encode_the_link_and_text():
    url = "https://darkhours.app/share?q=A+%26+B&date=2027-01-09"
    targets = _run(f"return m.shareTargets({json.dumps(url)}, 'A & B', 'A & B: 8.4/10')")
    assert [t["id"] for t in targets] == ["email", "whatsapp", "facebook", "reddit", "bluesky", "x"]
    for t in targets:
        sent = parse_qs(urlsplit(t["href"]).query)
        assert url in " ".join(v[0] for v in sent.values()), t["id"]


@pytest.mark.parametrize("args, expected", [
    ("true, true", True), ("true, false", False), ("false, true", False)])
def test_share_sheet_only_on_touch_devices(args, expected):
    assert _run(f"return m.usesShareSheet({args})") is expected


@pytest.mark.parametrize("query, approximate, street, menu, page", [
    ({"location": "Zion"}, False, False, None, None),
    ({"location": "123 Main St"}, False, True, "street address", "street address"),
    (SPOT, True, False, "approximate location", None),
    (SPOT, False, False, "exact location", "exact location"),
    ({}, False, False, None, None)])
def test_location_notes(query, approximate, street, menu, page):
    args = f"{json.dumps(query)}, {json.dumps(approximate)}, {json.dumps(street)}"
    for note, expected in zip(_run(f"return [m.locationNote({args}), m.pageNote({args})]"), (menu, page)):
        assert (expected in note) if expected else note is None
