"""The SPA's "Add to Home Screen" tip (apps/web/src/installTipRules.ts).

The logic tests run the TypeScript module under Node's type stripping and skip
where Node is missing or older than 22.6.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "apps" / "web" / "src"
MODULE = SRC / "installTipRules.ts"
CSS = SRC / "styles" / "15-install-tip.css"

SAFARI = "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1"
IPHONE = f"Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) {SAFARI}"
IPHONE_CHROME = IPHONE.replace("Version/26.0", "CriOS/140.0.0.0")
IPHONE_WEBVIEW = IPHONE.split(" Version/")[0] + " Mobile/15E148 Instagram 400.0"
MAC = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
       "(KHTML, like Gecko) Version/26.0 Safari/605.1.15")
WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
ANDROID = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36")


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


@pytest.mark.parametrize("ua, touch, nav_standalone, display_standalone, expected", [
    (IPHONE, 5, False, False, "ios"),
    (IPHONE_CHROME, 5, False, False, "ios"),
    (MAC, 5, False, False, "ios"),        # iPadOS Safari
    (MAC, 0, False, False, None),         # a real Mac
    (WINDOWS, 10, False, False, None),    # touch-screen PC
    (ANDROID, 5, False, False, "android"),
    (IPHONE_WEBVIEW, 5, False, False, None),
    (IPHONE, 5, True, False, None),       # opened from the Home Screen
    (IPHONE, 5, False, True, None),
    (ANDROID, 5, False, True, None),
])
def test_who_sees_the_tip(ua, touch, nav_standalone, display_standalone, expected):
    nav = json.dumps({"userAgent": ua, "maxTouchPoints": touch, "standalone": nav_standalone})
    assert _run(f"return m.tipPlatform({nav}, {json.dumps(display_standalone)})") == expected


def test_dismissal_is_remembered():
    assert _run("""
        const d = {}, s = { getItem: k => d[k] ?? null, setItem: (k, v) => { d[k] = v } }
        const before = m.readDismissed(() => s)
        m.writeDismissed(() => s)
        return [before, m.readDismissed(() => s)]
    """) == [False, True]


def test_blocked_storage_is_tolerated():
    assert _run("""
        const blocked = () => { throw new Error('SecurityError') }
        m.writeDismissed(blocked)
        return m.readDismissed(blocked)
    """) is False


def test_styles_use_theme_tokens_only():
    """A literal color would leak non-red light in night vision mode."""
    css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|oklch|oklab)\(", css)
