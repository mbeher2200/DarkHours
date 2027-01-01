"""The SPA's localStorage helpers (apps/web/src/env.ts).

Reading window.localStorage throws when the browser blocks site data, so every
access must go through them. The logic tests run the TypeScript module under
Node's type stripping and skip where Node is missing or older than 22.6.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "apps" / "web" / "src"
MODULE = SRC / "env.ts"

AVAILABLE = """{ localStorage: {
    getItem: k => data[k] ?? null,
    setItem: (k, v) => { data[k] = v },
    removeItem: k => { delete data[k] },
} }"""
BLOCKED = "{ get localStorage() { throw new Error('SecurityError') } }"
FULL = """{ localStorage: {
    getItem: k => data[k] ?? null,
    setItem: () => { throw new Error('QuotaExceededError') },
    removeItem: k => { delete data[k] },
} }"""


def _run(window: str, body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    if tuple(map(int, re.findall(r"\d+", version)[:2])) < (22, 6):
        pytest.skip(f"node {version.strip()} cannot run TypeScript")
    script = (f"const data = {{ theme: 'light' }};\n"
              f"globalThis.window = {window};\n"
              f"const {{ readLocalStorage: read, writeLocalStorage: write }} = "
              f"await import({json.dumps(MODULE.as_uri())});\n"
              f"console.log(JSON.stringify((() => {{ {body} }})()))")
    r = subprocess.run(
        [node, "--experimental-strip-types", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_available_storage_is_used_directly():
    assert _run(AVAILABLE, """
        const seen = [read('theme'), read('units')]
        write('theme', 'dark'); write('units', 'si')
        seen.push({ ...data }, read('theme'))
        write('theme', null)
        seen.push({ ...data }, read('theme'))
        data.units = 'imperial'   // another tab
        return [...seen, read('units')]
    """) == ["light", None, {"theme": "dark", "units": "si"}, "dark", {"units": "si"}, None, "imperial"]


def test_blocked_storage_keeps_settings_until_reload():
    assert _run(BLOCKED, """
        const seen = [read('theme')]
        write('theme', 'dark'); seen.push(read('theme'))
        write('theme', null); seen.push(read('theme'))
        return seen
    """) == [None, "dark", None]


def test_failed_write_wins_over_the_stored_value():
    assert _run(FULL, """
        write('theme', 'dark')
        const after = read('theme')
        write('theme', null)
        return [after, read('theme')]
    """) == ["dark", None]


def test_no_server_side_access():
    assert _run("undefined", "return read('theme')") is None


def test_no_direct_storage_access_in_the_app():
    direct = re.compile(r"\b(?:localStorage|sessionStorage)\s*(?:\?\.|\.|\[)")
    offenders = [
        f"{p.relative_to(SRC)}:{n}"
        for p in sorted(SRC.rglob("*.ts*")) if p != MODULE
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if direct.search(line)
    ]
    assert not offenders, f"use readLocalStorage/writeLocalStorage from env.ts: {offenders}"
