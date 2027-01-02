"""The 1200x630 picture in a shared night's link preview."""
import io
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_ASSETS = Path(__file__).parent / "assets"
_INK, _DIM = "#FFFFFF", "#C9CCD1"
# The dark theme's band inks (apps/web/src/styles/02a-dark-mode.css).
_BAND = {"Excellent": "#6FC6A8", "Good": "#93AFE6", "Fair": "#E5B266", "Poor": "#EC8C86"}
_LOGO = (("#D9534F", 14), ("#F0AD4E", 20), ("#3F8F74", 10), ("#5BC0DE", 24))
_LEFT, _RIGHT = 56, 1144


@lru_cache(maxsize=32)
def _font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_ASSETS / f"IBMPlexSans-{weight}.ttf"), size)


@lru_cache(maxsize=1)
def _background() -> Image.Image:
    with Image.open(_ASSETS / "share-card.jpg") as im:
        return im.convert("RGB")


def _moon(lit: float, size: int) -> Image.Image:
    """The Moon as it looks from the northern hemisphere. `lit` is percent, negative
    while waning."""
    with Image.open(_ASSETS / "moon.jpg") as im:
        face = np.asarray(im.convert("L").resize((size, size), Image.Resampling.LANCZOS), float)
    axis = (np.arange(size) + 0.5) / size * 2 - 1
    x, y = np.meshgrid(axis if lit >= 0 else -axis, axis)
    edge = np.sqrt(np.clip(1 - y**2, 0, None))
    sunlit = np.clip((x - (1 - abs(lit) / 50) * edge) * size / 2 + 0.5, 0, 1)
    disc = np.clip((1 - np.hypot(x, y)) * size / 2 + 0.5, 0, 1)
    shade = np.clip(face * 1.15, 0, 255) * (0.32 + 0.68 * sunlit)
    return Image.fromarray(np.dstack([shade] * 3 + [disc * 255]).astype("uint8"), "RGBA")


@lru_cache(maxsize=1)
def _no_glyph() -> bytes:
    return bytes(_font("SemiBold", 40).getmask("\uffff"))


def can_draw(text: str) -> bool:
    """False when the font lacks a character, so a name never shows as empty boxes."""
    font = _font("SemiBold", 40)
    return all(c.isspace() or bytes(font.getmask(c)) != _no_glyph() for c in set(text))


def _fit(draw, text: str, width: int, sizes) -> tuple[str, ImageFont.FreeTypeFont]:
    for size in sizes:
        font = _font("SemiBold", size)
        if draw.textlength(text, font=font) <= width:
            return text, font
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…", font


def draw_card(*, place: str | None, day: str | None, generated: str | None,
              score: float | None, label: str | None, moon: float | None,
              facts: list[tuple[str, str]]) -> bytes:
    """JPEG bytes. `facts` are (name, value) pairs for the row along the bottom."""
    im = _background().copy()
    d = ImageDraw.Draw(im)

    for i, (color, width) in enumerate(_LOGO):
        y = 44 + i * 12
        d.rectangle((_LEFT, y, _LEFT + width * 2, y + 7), fill=color)
    d.text((_LEFT + 66, 66), "DarkHours", font=_font("SemiBold", 42), fill=_INK, anchor="lm")
    d.text((_LEFT, 120), "https://darkhours.app", font=_font("Medium", 24), fill=_DIM, anchor="ls")

    name, font = _fit(d, place or "Night Sky Planner", _RIGHT - _LEFT, (76, 66, 56, 48))
    d.text((_LEFT, 214), name, font=font, fill=_INK, anchor="ls")
    if day:
        d.text((_LEFT, 262), day, font=_font("Medium", 36), fill=_DIM, anchor="ls")

    if score is not None and label:
        number, big = f"{score:.1f}", _font("SemiBold", 156)
        d.text((_LEFT - 6, 430), number, font=big, fill=_BAND[label], anchor="ls")
        x = _LEFT + 20 + d.textlength(number, font=big)
        d.text((x, 368), "out of 10", font=_font("Medium", 30), fill=_DIM, anchor="ls")
        d.text((x, 428), label, font=_font("SemiBold", 60), fill=_BAND[label], anchor="ls")
    if generated:
        d.text((_LEFT, 474), generated, font=_font("Medium", 18), fill=_DIM, anchor="ls")

    if facts:
        d.line((_LEFT, 500, _RIGHT, 500), fill="#5A5E66", width=2)
        step = (_RIGHT - _LEFT) / 4
        for i, (title, value) in enumerate(facts):
            x = _LEFT + i * step
            d.text((x, 544), title, font=_font("Medium", 24), fill=_DIM, anchor="ls")
            if title == "Moon" and moon is not None:
                picture = _moon(moon, 44)
                im.paste(picture, (round(x), 553), picture)
                x += 56
            d.text((x, 588), value, font=_font("SemiBold", 38), fill=_INK, anchor="ls")

    out = io.BytesIO()
    im.save(out, "JPEG", quality=84, optimize=True)
    return out.getvalue()
