"""The short place name on a shared night: "Moab, UT", "Tokyo, Japan" or
"Zion National Park"."""
import json
import re
from functools import lru_cache
from pathlib import Path

_STATES = dict(s.rsplit(" ", 1) for s in (
    "Alabama AL,Alaska AK,Arizona AZ,Arkansas AR,"
    "California CA,Colorado CO,Connecticut CT,Delaware DE,"
    "District of Columbia DC,Florida FL,Georgia GA,Hawaii HI,"
    "Idaho ID,Illinois IL,Indiana IN,Iowa IA,"
    "Kansas KS,Kentucky KY,Louisiana LA,Maine ME,"
    "Maryland MD,Massachusetts MA,Michigan MI,Minnesota MN,"
    "Mississippi MS,Missouri MO,Montana MT,Nebraska NE,"
    "Nevada NV,New Hampshire NH,New Jersey NJ,New Mexico NM,"
    "New York NY,North Carolina NC,North Dakota ND,Ohio OH,"
    "Oklahoma OK,Oregon OR,Pennsylvania PA,Puerto Rico PR,"
    "Rhode Island RI,South Carolina SC,South Dakota SD,Tennessee TN,"
    "Texas TX,Utah UT,Vermont VT,Virginia VA,"
    "Washington WA,West Virginia WV,Wisconsin WI,Wyoming WY"
).split(","))
_CODES = set(_STATES.values())
_US = {"United States", "United States of America", "USA"}
_LANDMARK = re.compile(
    r"(national|state|county|provincial|regional|memorial|dark sky) (park|forest|monument|seashore|lakeshore|preserve|reserve|recreation area|beach|historic(al)? (site|park)|grassland|wildlife refuge)s?\b"
    r"|\b(campground|campsite|trailhead|observatory|wilderness|overlook|viewpoint|recreation area|wildlife refuge|picnic area)\b", re.I)
_STREET = re.compile(
    r"^\d+[a-z]?([-/]\d+[a-z]?)*\s+(\S+\s+){1,5}?(street|st|avenue|ave|road|rd|drive|dr|lane|ln|"
    r"court|ct|boulevard|blvd|way|place|pl|circle|cir|terrace|ter|trail|trl|parkway|pkwy|highway|hwy|loop)\b", re.I)


_MAX_NAME = 200
_UNIT = re.compile(r"^(#|(apartment|apt|unit|suite|ste|flat|floor|room|rm)\b)", re.I)
_POSTAL = re.compile(r"^\d{4,6}\s+(?=[^\d\s])")          # "10827 Berlin"
# "N6W23001 Bluemound Rd" and "One Main Street"
_ODD_STREET = re.compile(
    r"^([nsew]\d+[nsew]?\d*|one|two|three|four|five|six|seven|eight|nine|ten)\s+(\S+\s+){1,4}?"
    r"(street|st|avenue|ave|road|rd|drive|dr|lane|ln|boulevard|blvd|way|plaza)\b", re.I)
# "10 Broadway" and "Hauptstraße 12", but not "100 Mile House" or "Route 66".
_LEADING = re.compile(r"^\d+[a-z]?([-/]\d+[a-z]?)*\s+(?!(miles?|palms|islands?|sisters|apostles|lakes?|peaks?|"
                      r"pines|oaks|forks|corners|rivers|springs)\b)[^\d\s]", re.I)
_TRAILING = re.compile(r"^(?!.*\b(route|highway|hwy|interstate|area|site|campsite|mile|km|zone|loop|"
                       r"exit|district)\b)[^\d]{3,}\s\d+\s?[a-z]?([-/]\d+[a-z]?)*$", re.I)


def _is_address(part: str, more: bool) -> bool:
    """`more` is whether a town or region follows: a number alone is weak evidence."""
    # Streets first: "123 Overlook Dr" is not an overlook.
    if _STREET.match(part) or _ODD_STREET.match(part):
        return True
    marks = list(_LANDMARK.finditer(part))
    # "5 Observatory Sq" goes on after the landmark word, "3 Sisters Wilderness" ends on it.
    if marks and not (more and part[0].isdigit() and marks[-1].end() < len(part)):
        return False
    return more and bool(_LEADING.match(part) or _TRAILING.match(part))


def _parts(name: str) -> list[str]:
    return [p.strip() for p in name[:_MAX_NAME].split(",") if p.strip()]


def _without_unit(parts: list[str]) -> list[str]:
    return parts[1:] if len(parts) > 1 and _UNIT.match(parts[0]) else parts


def is_street_address(name: str) -> bool:
    """A searched address, which may be someone's home."""
    parts = _parts(name)
    if parts and _UNIT.match(parts[0]) and any(c.isdigit() for c in parts[0]):
        return True              # "Apt 4, 123 Main St" or "Unit 4/12 Smith St"
    return bool(parts) and _is_address(parts[0], len(parts) > 1)


@lru_cache(maxsize=1)
def _countries() -> dict:
    """Country names by ISO 3166 three-letter code and by time zone."""
    return json.loads((Path(__file__).parent / "assets" / "countries.json").read_text("utf-8"))


def place_label(name: str, tz_name: str | None = None) -> str:
    """Short form of a display name. A town gets its US state or its country, a landmark
    stands alone, and a street address becomes its town. `tz_name` settles the country
    outside the US, where a name can be only a town or end in a local code."""
    if "°" in name:
        return name              # coordinates
    parts = _without_unit(_parts(name))
    # "10827 Berlin, DEU" is a town; "4455 Broadway, Denver, CO" is not.
    town = len(parts) == 2 and _POSTAL.match(parts[0]) and not _STREET.match(parts[0])
    if len(parts) > 1 and not town and _is_address(parts[0], True):
        parts = parts[1:]
    while len(parts) > 1 and parts[0][0].isdigit() and not re.search(r"[^\W\d_]{2}", parts[0]):
        parts = parts[1:]        # a postal code
    if parts and not _LANDMARK.search(parts[0]):
        parts[0] = _POSTAL.sub("", parts[0])
    if not parts:
        return ""
    first, rest = parts[0][0].upper() + parts[0][1:], parts[1:]
    if _LANDMARK.search(first):
        return first
    countries = _countries()
    abroad = countries["zones"].get(tz_name)       # None in the US
    if abroad or not rest:
        region = abroad
    elif rest[-1] in _US or rest[-1].split()[0] in _CODES:       # "GA" or "GA 30075"
        words = [p.split()[0] if p.split()[0] in _CODES else p for p in rest]
        region = next((_STATES.get(p, p) for p in reversed(words)
                       if p in _STATES or p in _CODES), None)
    else:
        region = countries["codes"].get(rest[-1], rest[-1])
    return first if region in (None, first) else f"{first}, {region}"
