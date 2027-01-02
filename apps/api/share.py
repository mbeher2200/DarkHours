"""The /share page and its preview picture: one shared night, then the app.

Messaging and social apps build a preview from the HTML they fetch and do not run
the page's script, so the place, date and score have to be in the markup. The
numbers come from the link, as they were when shared; nothing here runs the engine.
"""
import html
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from urllib.parse import urlencode

SITE = os.environ.get("PYNIGHTSKY_SITE_URL", "https://darkhours.app").rstrip("/")
_TITLE = "DarkHours: Dark Sky & Astrophotography Planner"
_FIRST_SHARE = datetime(2026, 1, 1, tzinfo=timezone.utc)      # no link is older
_ABOUT = "Clouds, moonlight, light pollution and dark hours for any location."


@dataclass(frozen=True)
class Snapshot:
    """The numbers of the report that was shared. Any of them may be missing."""
    score: float | None = None
    weather: float | None = None
    moon: float | None = None      # percent lit, negative while waning
    dark: float | None = None      # hours, without cloudy ones when there is a forecast
    bortle: int | None = None
    generated: datetime | None = None   # UTC

    def text(self) -> str:
        """The link's `s` value, rebuilt from the values that were accepted."""
        nums = (self.score, self.weather, self.moon, self.dark, self.bortle)
        when = f"{self.generated:%Y%m%dT%H%M}" if self.generated else ""
        return "_".join([*("" if v is None else f"{round(v, 3):g}" for v in nums), when])


def _number(text: str, hi: float, lo: float = 0) -> float | None:
    try:
        v = float(text)
    except ValueError:
        return None
    return v + 0.0 if lo <= v <= hi else None      # + 0.0: no "-0.0"


def parse_snapshot(text: str | None) -> Snapshot:
    """"8.7_9.4_-3_11.2_2_20270102T0442", in Snapshot's order (shareRules.ts snapshot())."""
    parts = (text or "").split("_")
    if len(parts) != 6:
        return Snapshot()
    bortle = _number(parts[4], 9)
    try:
        when = datetime.strptime(parts[5], "%Y%m%dT%H%M").replace(tzinfo=timezone.utc)
        if not _FIRST_SHARE <= when <= datetime.now(timezone.utc) + timedelta(hours=1):
            when = None
    except ValueError:
        when = None
    return Snapshot(_number(parts[0], 10), _number(parts[1], 10), _number(parts[2], 100, -100),
                    _number(parts[3], 24), int(bortle) if bortle else None, when)


def score_label(score: float) -> str:
    """Same bands as scoreLabel in apps/web/src/format.ts."""
    if score >= 8:
        return "Excellent"
    if score >= 6:
        return "Good"
    return "Fair" if score >= 4 else "Poor"


def _hm(hours: float) -> str:
    minutes = round(hours * 60)
    return f"{minutes // 60}h {minutes % 60}m"


def facts(s: Snapshot) -> list[tuple[str, str]]:
    """(name, value) pairs for the picture."""
    out = []
    if s.weather is not None:
        out.append(("Weather", f"{s.weather:.1f} / 10"))
    if s.moon is not None:
        out.append(("Moon", f"{abs(s.moon):.0f}% lit"))
    if s.dark is not None:
        out.append(("Moonless" if s.weather is None else "Moonless and Clear", _hm(s.dark) if s.dark else "None"))
    if s.bortle is not None:
        out.append(("Light Pollution", f"Bortle {s.bortle}"))
    return out


def generated_text(s: Snapshot, tz: tzinfo | None, night: date | None) -> str | None:
    """"Forecast from Jan 2, 2027, 04:42 UTC". "As of" when it is not a forecast: no weather
    in the numbers, or the night was already over at the place."""
    if s.generated is None:
        return None
    t = s.generated
    morning = datetime.combine(night, time(6)) + timedelta(days=1) if night else datetime.max
    over = t.astimezone(tz or timezone.utc).replace(tzinfo=None) > morning
    label = "As of" if s.score is None or over else "Forecast from"
    return f"{label} {t:%b} {t.day}, {t.year}, {t:%H:%M} UTC"


def _about(s: Snapshot, tz: tzinfo | None, night: date | None) -> str:
    bits = []
    if s.moon is not None:
        bits.append(f"Moon {abs(s.moon):.0f}% lit")
    if s.dark is not None:
        sky = "moonless" if s.weather is None else "moonless and clear"
        bits.append(f"{_hm(s.dark)} {sky}" if s.dark else f"no {sky} hours")
    if s.bortle is not None:
        bits.append(f"Bortle {s.bortle}")
    line = f"{', '.join(bits)}. " if bits else ""
    if when := generated_text(s, tz, night):
        line += f"{when}."
    return line.strip() or _ABOUT


def render(*, place: str | None, tz: tzinfo | None, params: dict, night: date | None,
           snap: Snapshot) -> str:
    """HTML for a shared night. `params` are the validated q / lat / lon / date values."""
    title, about, image, alt = _TITLE, _ABOUT, f"{SITE}/og.jpg", "DarkHours: Night Sky Planner"
    query = dict(params)
    if snap != Snapshot():
        query["s"] = snap.text()
    if place:
        title = place + (f", {night:%a, %b} {night.day}, {night.year}" if night else "")
        if snap.score is not None:
            title += f": {snap.score:.1f}/10, {score_label(snap.score)}"
        about, alt = _about(snap, tz, night), title
        image = f"{SITE}/share-card.jpg?{urlencode(query)}"
    app_url = f"/?{urlencode({**params, 'ref': 'share'})}" if params else "/"

    t, a, i, alt = (html.escape(v) for v in (title, about, image, alt))
    u, go = html.escape(f"{SITE}/share?{urlencode(query)}"), html.escape(app_url)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#FAFAF8">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#181818">
<script src="/page-theme.js"></script>
<style>
html {{ background: #FAFAF8; color: #2C2F36; font: 16px system-ui, sans-serif; color-scheme: light; }}
a {{ color: #23488A; }}
html.dark-mode {{ background: #181818; color: #CDCDCD; color-scheme: dark; }}
html.dark-mode a {{ color: #89A9E8; }}
@media (prefers-color-scheme: dark) {{
html:not(.light-mode) {{ background: #181818; color: #CDCDCD; color-scheme: dark; }}
html:not(.light-mode) a {{ color: #89A9E8; }}
}}
html.red-mode:root {{ background: #000000; color: #c20000; color-scheme: dark; }}
html.red-mode:root a {{ color: #d10000; }}
</style>
<title>{t}</title>
<meta name="description" content="{a}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="DarkHours">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{a}">
<meta property="og:url" content="{u}">
<meta property="og:image" content="{i}">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="{alt}">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<script src="/share-open.js" defer></script>
</head>
<body>
<p><a id="open" href="{go}">Open this night in DarkHours</a></p>
</body>
</html>
"""


def card(*, place: str | None, tz: tzinfo | None, night: date | None, snap: Snapshot) -> bytes:
    from . import share_card   # Pillow loads only when a picture is drawn
    if place and not share_card.can_draw(place):
        place = None
    return share_card.draw_card(
        place=place,
        day=f"{night:%A, %B} {night.day}, {night.year}" if night else None,
        generated=generated_text(snap, tz, night),
        score=snap.score,
        label=score_label(snap.score) if snap.score is not None else None,
        moon=snap.moon,
        facts=facts(snap))
