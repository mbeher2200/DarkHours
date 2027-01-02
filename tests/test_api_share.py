"""GET /share and /share-card.jpg: the link preview for a shared night. Hermetic: saved names are stubbed."""

from __future__ import annotations

import io
import re
from datetime import date
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import apps.api.main as main_mod

client = TestClient(main_mod.app)
SNAP = "8.4_9.4_-3_11.2_2_20261202T0442"


@pytest.fixture(autouse=True)
def _saved_names(monkeypatch):
    def geocoded(*a, **k):
        raise AssertionError("a share link must not geocode")
    monkeypatch.setattr(main_mod._loc, "resolve", geocoded)
    monkeypatch.setattr(main_mod._loc, "reverse_geocode", geocoded)
    _save(monkeypatch, "Zion National Park, UT, USA")
    monkeypatch.setattr(main_mod._loc, "saved_area", lambda la, lo: "Springdale, UT")


def _save(monkeypatch, name):
    monkeypatch.setattr(main_mod._loc, "saved_place",
                        lambda q: name and (name, "America/Denver"))


def _get(**params):
    r = client.get("/share", params=params)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    og = {k: unescape(v) for k, v in
          re.findall(r'<meta property="og:(\w+)" content="([^"]*)">', r.text)}
    opens = unescape(re.search(r'id="open" href="([^"]*)"', r.text)[1])
    return r, og, opens


def test_preview_names_the_place_night_and_score():
    r, og, opens = _get(q="zion", date="2027-01-09", s=SNAP)
    assert og["title"] == "Zion National Park, Sat, Jan 9, 2027: 8.4/10, Excellent"
    assert og["description"] == ("Moon 3% lit, 11h 12m moonless and clear, Bortle 2. "
                                 "Forecast from Dec 2, 2026, 04:42 UTC.")
    image = urlsplit(og["image"])
    assert image.path == "/share-card.jpg"
    assert parse_qs(image.query) == {"q": ["zion"], "date": ["2027-01-09"], "s": [SNAP]}
    assert og["url"].startswith("https://darkhours.app/share?")
    assert parse_qs(urlsplit(opens).query) == {
        "q": ["zion"], "date": ["2027-01-09"], "ref": ["share"]}
    assert "max-age=3600" in r.headers["cache-control"]


def test_coordinates():
    _, og, opens = _get(lat="37.3", lon="-113.03", date="2027-01-09")
    assert og["title"] == "Springdale, UT, Sat, Jan 9, 2027"
    assert parse_qs(urlsplit(opens).query)["lat"] == ["37.3"]


@pytest.mark.parametrize("params", [
    {}, {"lat": "999", "lon": "1"}, {"lat": "nan", "lon": "1"}, {"q": "x" * 300}])
def test_unusable_link_opens_the_home_page(params):
    _, og, opens = _get(**params)
    assert og["title"].startswith("DarkHours")
    assert opens == "/"


def test_bad_date_and_score_are_dropped():
    _, og, opens = _get(q="zion", date="soon", s="99_x_-101_nan_12_2027")
    assert og["title"] == "Zion National Park"
    assert og["description"].startswith("Clouds, moonlight")
    assert "date" not in opens


def test_unsaved_place_gets_the_standard_preview(monkeypatch):
    _save(monkeypatch, None)
    r, og, opens = _get(q="Win a prize", s=SNAP)
    assert og["title"].startswith("DarkHours") and og["image"].endswith("/og.jpg")
    assert opens.startswith("/?q=Win+a+prize")
    assert r.headers["cache-control"] == "public, max-age=60"
    r = client.get("/share-card.jpg", params={"q": "Win a prize", "s": SNAP}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (307, "/og.jpg")


def test_unsaved_coordinates_are_shown_as_coordinates(monkeypatch):
    monkeypatch.setattr(main_mod._loc, "saved_area", lambda la, lo: None)
    r, og, _ = _get(lat="37.3", lon="-113.03")
    assert og["title"] == "37.30°, -113.03°"
    assert r.headers["cache-control"] == "public, max-age=60"


def test_switched_off_links_still_open_and_look_nothing_up(monkeypatch):
    def looked_up(*a):
        raise AssertionError("looked up while switched off")
    for name in ("saved_place", "saved_area", "timezone_for"):
        monkeypatch.setattr(main_mod._loc, name, looked_up)
    monkeypatch.setattr(main_mod._ff, "enabled", lambda name, default=True: name != "share_previews")
    _, og, opens = _get(q="zion", date="2027-01-09", s=SNAP)
    assert og["title"].startswith("DarkHours")
    assert opens == "/?q=zion&date=2027-01-09&ref=share"
    for params in ({"q": "zion", "s": SNAP}, {"lat": "1", "lon": "1"}):
        r = client.get("/share-card.jpg", params=params, follow_redirects=False)
        assert r.headers["location"] == "/og.jpg"


@pytest.mark.parametrize("when", ["00010101T0000", "19700101T0000", "99991231T2359"])
@pytest.mark.parametrize("path", ["/share", "/share-card.jpg"])
def test_an_impossible_time_is_dropped(path, when):
    r = client.get(path, params={"q": "zion", "s": f"8_9_3_1_2_{when}"})
    assert r.status_code == 200


def test_minus_zero_is_zero():
    assert ": 0.0/10" in _get(q="zion", s="-0_1_1_1_1_")[1]["title"]


def test_control_characters_in_a_name_become_spaces(monkeypatch):
    _save(monkeypatch, "Zion\nNational\u202e  Park, UT, USA")
    assert _get(q="zion")[1]["title"] == "Zion National Park"
    assert client.get("/share-card.jpg", params={"q": "zion"}).status_code == 200


def test_the_page_follows_the_theme_before_it_shows():
    text = client.get("/share", params={"q": "zion"}).text
    head = text[:text.index("</head>")]
    assert '<script src="/page-theme.js"></script>' in head      # not deferred
    red = re.findall(r"html\.red-mode:root[^}]*\{([^}]*)\}", head)
    colors = re.findall(r"#[0-9a-fA-F]{6}", " ".join(red))
    assert len(colors) == 3 and all(c[3:] == "0000" for c in colors)


def test_markup_in_a_value_is_escaped(monkeypatch):
    _save(monkeypatch, '<b>"x"</b>')
    r, _, _ = _get(q='"><script>alert(1)</script>')
    assert "<script>alert" not in r.text and "<b>" not in r.text


def test_numbers_are_rewritten_not_echoed():
    r, og, _ = _get(q="zion", s="0" * 2000 + "8.4_9.4_-3_11.2_2_20261202T0442")
    assert parse_qs(urlsplit(og["url"]).query)["s"] == [SNAP]
    assert "0" * 50 not in r.text


def test_a_future_time_is_dropped():
    _, og, _ = _get(q="zion", s="8.4_9.4_3_11.2_2_20990101T0000")
    assert "Forecast from" not in og["description"]


@pytest.mark.parametrize("snap, night, label", [
    (SNAP, date(2026, 12, 5), "Forecast from"),
    (SNAP, date(2026, 12, 1), "Forecast from"),      # during the night
    (SNAP, date(2026, 11, 30), "As of"),             # the night was over
    (SNAP.replace("8.4_9.4", "_"), date(2027, 3, 1), "As of")])   # no weather yet
def test_only_a_forecast_is_called_one(snap, night, label):
    from apps.api.share import generated_text, parse_snapshot
    text = generated_text(parse_snapshot(snap), None, night)
    assert text == f"{label} Dec 2, 2026, 04:42 UTC"


def test_a_night_ends_by_the_clock_at_the_place():
    from zoneinfo import ZoneInfo
    from apps.api.share import generated_text, parse_snapshot
    snap = parse_snapshot(SNAP.replace("20261202T0442", "20261202T1000"))   # 3 AM in Denver
    night = date(2026, 12, 1)
    assert generated_text(snap, ZoneInfo("America/Denver"), night).startswith("Forecast from")
    assert generated_text(snap, None, night).startswith("As of")


def test_head_requests_work():
    assert client.head("/share", params={"q": "zion"}).status_code == 200


def test_saved_names_come_from_reports(monkeypatch):
    from darkhours import darksky, location
    monkeypatch.undo()
    store: dict = {}
    monkeypatch.setattr(location.cache, "get", store.get)
    monkeypatch.setattr(location.cache, "set", lambda k, v, ttl_seconds=None: store.update({k: v}) or True)
    monkeypatch.setattr(location, "_remembered", set())
    monkeypatch.setattr(darksky, "_poi_reverse_name", lambda la, lo: None)
    location.remember_area(37.29812, -113.02649, "Springdale, UT")
    assert location.saved_area(37.3, -113.03) == "Springdale, UT"
    assert location.saved_area(10, 10) is None
    monkeypatch.setattr(location.cache, "set", lambda *a, **k: False)
    location.remember_area(45.0, -110.0, "Lost")                       # not stored ...
    monkeypatch.setattr(location.cache, "set", lambda k, v, ttl_seconds=None: store.update({k: v}) or True)
    location.remember_area(45.0, -110.0, "Kept")                       # ... so tried again
    assert location.saved_area(45.0, -110.0) == "Kept"
    location.remember_area(37.2999, -113.0301, "Another name")
    assert location.saved_area(37.3, -113.03) == "Springdale, UT"      # the first one stays
    for lat, lon, in_link in [(51.4779, -0.0015, (51.48, 0.0)), (-0.001, 20.0, (0.0, 20.0)),
                              (37.125, -84.125, (37.13, -84.13))]:      # as toFixed(2) rounds
        location.remember_area(lat, lon, f"Name {lat}")
        assert location.saved_area(*in_link) == f"Name {lat}"
    monkeypatch.setattr(location, "_mem_geocode", {"zion": {"display_name": "Zion", "tz_name": "UTC"}})
    monkeypatch.setattr(location, "_get", lambda k: None)
    assert location.saved_place(" Zion ") == ("Zion", "UTC")
    assert location.saved_place("elsewhere") is None


@pytest.mark.parametrize("params", [
    {"q": "zion", "date": "2027-01-09", "s": SNAP}, {"q": "zion"}, {"q": "zion", "s": "bad"},
    {"lat": "37.3", "lon": "-113.03"}, {"q": "zion", "s": "__100_0__"}])
def test_card_is_a_preview_sized_jpeg(params):
    r = client.get("/share-card.jpg", params=params)
    assert r.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(r.content)) as im:
        assert (im.format, im.size) == ("JPEG", (1200, 630))
    assert len(r.content) < 300_000


def test_card_handles_long_and_unsupported_names(monkeypatch):
    from apps.api import share_card
    assert share_card.can_draw("Þingvellir National Park")
    assert not share_card.can_draw("富士山")
    for name in ("W" * 5000, "富士山"):
        _save(monkeypatch, name)
        assert client.get("/share-card.jpg", params={"q": "x", "s": SNAP}).status_code == 200


@pytest.mark.parametrize("lit, left, right", [(25, False, True), (-25, True, False),
                                              (100, True, True), (0, False, False)])
def test_moon_is_lit_on_the_right_side(lit, left, right):
    from apps.api.share_card import _moon
    im = _moon(lit, 44).convert("L")
    assert [im.getpixel((x, 22)) > 90 for x in (4, 39)] == [left, right]


@pytest.mark.parametrize("snap, name, value", [
    (SNAP, "Moonless and Clear", "11h 12m"),
    ("8_9_-3_0_2_20261202T0442", "Moonless and Clear", "None"),
    ("__-3_11.2_2_20261202T0442", "Moonless", "11h 12m")])      # no forecast
def test_dark_hours_on_the_card(snap, name, value):
    from apps.api.share import facts, parse_snapshot
    assert (name, value) in facts(parse_snapshot(snap))


def test_open_water_has_no_name(monkeypatch):
    from darkhours import darksky, location
    monkeypatch.undo()
    monkeypatch.setattr(darksky, "_poi_reverse_name", lambda la, lo: None)
    monkeypatch.setattr(darksky, "_settlement", lambda la, lo: darksky._OVER_WATER)
    assert location.reverse_geocode(0, -30) is None


@pytest.fixture
def _night(monkeypatch):
    """/night with the engine stubbed: only what it adds for sharing is under test."""
    saved = []
    monkeypatch.undo()
    monkeypatch.setattr(main_mod, "assemble_night", lambda *a, **k: object())
    monkeypatch.setattr(main_mod, "night_report_to_dict", lambda r: {"display_name": "x"})
    monkeypatch.setattr(main_mod._loc, "parking_for", lambda la, lo: None)
    monkeypatch.setattr(main_mod._loc, "remember_area", lambda *a: saved.append(a))

    def get(**params):
        r = client.get("/night", params={"weather": "false", **params})
        assert r.status_code == 200, r.text
        main_mod._name_saver.submit(lambda: None).result(timeout=5)      # let the save finish
        return r.json()
    return get, saved


def test_night_gives_the_short_name_and_saves_it_for_links(_night, monkeypatch):
    get, saved = _night
    monkeypatch.setattr(main_mod._loc, "reverse_geocode", lambda la, lo: "Moab, UT")
    body = get(lat=38.5733, lon=-109.5498)
    assert (body["short_name"], body["street_address"]) == ("Moab, UT", False)
    assert saved == [(38.5733, -109.5498, "Moab, UT")]


def test_night_flags_a_street_address_and_saves_nothing_for_a_search(_night, monkeypatch):
    get, saved = _night
    monkeypatch.setattr(main_mod._loc, "resolve", lambda q: (
        40.0, -105.0, "123 Overlook Dr, Boulder, CO, 80302, USA", "America/Denver"))
    body = get(location="123 Overlook Dr, Boulder")
    assert (body["short_name"], body["street_address"]) == ("Boulder, CO", True)
    assert saved == []


def test_night_saves_no_name_for_unnamed_coordinates(_night, monkeypatch):
    get, saved = _night
    monkeypatch.setattr(main_mod._loc, "reverse_geocode", lambda la, lo: None)
    assert "°" in get(lat=38.5733, lon=-109.5498)["short_name"]
    assert saved == []


def test_a_link_reads_only_the_area_name(monkeypatch):
    """Not the finer lookup cache, which would show where a report was made."""
    from darkhours import darksky, location
    monkeypatch.undo()
    asked = []
    monkeypatch.setattr(location.cache, "get", lambda k: asked.append(k))
    monkeypatch.setattr(darksky, "_poi_reverse_name", lambda la, lo: None)
    assert location.saved_area(44.123, -110.457) is None
    assert asked == ["area_name|44.12|-110.46"]
