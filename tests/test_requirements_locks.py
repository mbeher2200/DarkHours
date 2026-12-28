"""The locked requirements files agree with their sources and with each other."""
import pathlib
import re

import pytest

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SOURCES = sorted(_REPO.glob("requirements*.in")) + [_REPO / "cdk" / "requirements.in"]
_PIN = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s\\;]+)", re.M)


def _pins(path):
    return {re.sub(r"[-_.]+", "-", name).lower(): version
            for name, version in _PIN.findall(path.read_text())}


@pytest.mark.parametrize("source", _SOURCES, ids=lambda p: str(p.relative_to(_REPO)))
def test_lock_matches_its_source(source):
    locked = _pins(source.with_suffix(".txt"))
    assert locked
    assert {n: locked.get(n) for n in _pins(source)} == _pins(source)


@pytest.mark.parametrize("source", _SOURCES, ids=lambda p: str(p.relative_to(_REPO)))
def test_every_locked_package_has_a_hash(source):
    text = source.with_suffix(".txt").read_text()
    entries = re.split(r"^(?=[A-Za-z0-9])", text, flags=re.M)[1:]
    assert entries
    assert [e.split()[0] for e in entries if "--hash=sha256:" not in e] == []


def test_root_locks_share_one_version_per_package():
    """Otherwise the tests run on different versions than the Lambdas ship."""
    seen = {}
    for source in _SOURCES[:-1]:
        for name, version in _pins(source.with_suffix(".txt")).items():
            seen.setdefault(name, {}).setdefault(version, []).append(source.stem)
    assert {n: v for n, v in seen.items() if len(v) > 1} == {}
