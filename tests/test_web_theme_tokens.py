"""Invariants of the SPA's theme token blocks (apps/web/src/styles/).

The dark theme is declared twice in 02a-dark-mode.css: once for the explicit
.dark-mode override and once inside @media (prefers-color-scheme: dark). Both
must set the same tokens to the same values. Red night-vision mode must also
redefine every token the dark theme sets, or a dark-device user in red mode
would get non-red light from the dark values.
"""

from __future__ import annotations

import re
from pathlib import Path

STYLES = Path(__file__).resolve().parents[1] / "apps" / "web" / "src" / "styles"
DARK = STYLES / "02a-dark-mode.css"
RED = STYLES / "02-red-mode.css"


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _block(css: str, selector: str) -> dict[str, str]:
    """Declarations of the first rule whose selector is exactly `selector`."""
    m = re.search(r"(?:^|[}\s])" + re.escape(selector) + r"\s*\{([^{}]*)\}", css)
    assert m, f"no rule for {selector!r}"
    decls = {}
    for part in m.group(1).split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            decls[k.strip()] = " ".join(v.split())
    return decls


def test_dark_override_and_media_blocks_match():
    css = _strip_comments(DARK.read_text(encoding="utf-8"))
    explicit = _block(css, "html.dark-mode")
    media = css[css.index("@media (prefers-color-scheme: dark)"):]
    system = _block(media, "html:not(.light-mode)")
    assert explicit == system


def test_red_mode_redefines_every_dark_token():
    dark = _block(_strip_comments(DARK.read_text(encoding="utf-8")), "html.dark-mode")
    red = _block(_strip_comments(RED.read_text(encoding="utf-8")), "html.red-mode")
    dark_tokens = {k for k in dark if k.startswith("--")}
    # --astro-mix / --astro-lit-mix are overridden by red mode's own banding rules.
    missing = dark_tokens - set(red) - {"--astro-mix", "--astro-lit-mix"}
    assert not missing, f"red mode leaves dark values in place: {sorted(missing)}"
