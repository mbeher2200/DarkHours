"""The locked requirements files agree with their sources and with each other."""
import pathlib
import re

import pytest
from packaging.requirements import Requirement

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SOURCES = sorted(_REPO.glob("requirements*.in")) + [_REPO / "cdk" / "requirements.in"]
_LOCK_ENTRY = re.compile(r"^([a-z0-9][a-z0-9._-]*)==([^\s\\;]+)(.*?)(?=^[a-z0-9]|\Z)", re.M | re.S)
_ids = {"ids": lambda p: str(p.relative_to(_REPO))}


def _name(text):
    return re.sub(r"[-_.]+", "-", text).lower()


def _requirements(source):
    """{(name, file that lists it): Requirement}, following `-r` lines."""
    found = {}
    for line in source.read_text().splitlines():
        line = re.sub(r"(^|\s)#.*", "", line).strip()
        if line.startswith("-r "):
            found.update(_requirements(source.parent / line[3:].strip()))
        elif line:
            req = Requirement(line)
            found[_name(req.name), str(source.relative_to(_REPO))] = req
    return found


def _locked(source):
    """{name: (version, rest of its entry)} from the .txt next to `source`."""
    return {_name(name): (version, rest) for name, version, rest
            in _LOCK_ENTRY.findall(source.with_suffix(".txt").read_text())}


@pytest.mark.parametrize("source", _SOURCES, **_ids)
def test_locked_versions_satisfy_the_source(source):
    locked = _locked(source)
    wrong = {name: (str(req), locked.get(name, ("missing",))[0])
             for (name, _), req in _requirements(source).items()
             if name not in locked or not req.specifier.contains(locked[name][0])}
    assert wrong == {}


@pytest.mark.parametrize("source", _SOURCES, **_ids)
def test_lock_lists_the_same_direct_packages_as_the_source(source):
    """pip-compile notes `-r <file>` on each package that a source file lists."""
    noted = {(name, path) for name, (_, rest) in _locked(source).items()
             for path in re.findall(r"^\s*#.*-r (\S+\.in)", rest, re.M)}
    assert noted == set(_requirements(source))


@pytest.mark.parametrize("source", _SOURCES, **_ids)
def test_every_locked_package_has_a_hash(source):
    locked = _locked(source)
    assert locked
    assert [name for name, (_, rest) in locked.items() if "--hash=sha256:" not in rest] == []


def test_root_locks_share_one_version_per_package():
    """Otherwise the tests run on different versions than the Lambdas ship."""
    seen = {}
    for source in _SOURCES[:-1]:
        for name, (version, _) in _locked(source).items():
            seen.setdefault(name, {}).setdefault(version, []).append(source.stem)
    assert {n: v for n, v in seen.items() if len(v) > 1} == {}
