"""place_label: the short place name on a shared night. The names are in the formats the
map services return."""

from __future__ import annotations

import pytest

from apps.api.place_label import is_street_address, place_label


@pytest.mark.parametrize("name, expected", [
    # US towns
    ("Moab, UT", "Moab, UT"),
    ("Savannah, Chatham County, Georgia, United States", "Savannah, GA"),
    ("Sedona, Coconino County, Arizona, United States", "Sedona, AZ"),
    ("Estes Park, CO, USA", "Estes Park, CO"),
    ("Park City, UT 84060, USA", "Park City, UT"),
    ("Washington, DC, USA", "Washington, DC"),
    ("Mauna Kea, HI, USA", "Mauna Kea, HI"),
    ("New York, United States", "New York"),
    ("84767, Springdale, UT, USA", "Springdale, UT"),
    ("San Juan, PRI", "San Juan, Puerto Rico"),
    # landmarks
    ("Zion National Park, Washington County, Utah, United States", "Zion National Park"),
    ("Death Valley National Park, State Hwy 190, Death Valley, CA, 92328, USA", "Death Valley National Park"),
    ("Craters of the Moon National Monument, 18 S Front St, Arco, ID, 83213, USA",
     "Craters of the Moon National Monument"),
    ("Jasper National Park, 48 Stan Wright Dr, Hinton, AB, T0E 1E0, CAN", "Jasper National Park"),
    ("Nineteenmile Campground, Wenatchee National Forest", "Nineteenmile Campground"),
    ("Bonneville Salt Flats, 935 E Wendover Blvd, Wendover, UT, 84083, USA", "Bonneville Salt Flats, UT"),
    # street addresses become the town
    ("1600 Pennsylvania Ave NW, Washington, DC, 20500, USA", "Washington, DC"),
    ("123 Main St, Springfield, IL 62701, USA", "Springfield, IL"),
    ("37 Rue Lacornée, 33000, Bordeaux, Gironde, Nouvelle-Aquitaine, FRA", "Bordeaux, France"),
    ("Hauptstraße 12, 10827, Berlin, DEU", "Berlin, Germany"),
    ("Hauptstraße 12, 10827 Berlin, DEU", "Berlin, Germany"),
    ("Apt 4, 123 Main St, Springfield, IL, USA", "Springfield, IL"),
    ("Flat 3, 10 High St, London, SW1A 1AA, GBR", "London, United Kingdom"),
    ("123 Overlook Dr, Boulder, CO, 80302, USA", "Boulder, CO"),
    ("45 Campground Rd, Ithaca, NY, USA", "Ithaca, NY"),
    ("123 Overlook Pt, Atlanta, GA, 30301, USA", "Atlanta, GA"),
    ("1000 Islands State Park, NY, USA", "1000 Islands State Park"),
    ("Kirchgasse 3/5, 1070, Wien, AUT", "Wien, Austria"),
    ("4/12 Smith St, Sydney, New South Wales, AUS", "Sydney, Australia"),
    ("10 Broadway, London, GBR", "London, United Kingdom"),
    ("4455 Broadway, Denver, CO, USA", "Denver, CO"),
    ("10827 Berlin, DEU", "Berlin, Germany"),
    ("N6W23001 Bluemound Rd, Waukesha, WI, 53188, USA", "Waukesha, WI"),
    # other countries
    ("Paris, Île-de-France, France métropolitaine, France", "Paris, France"),
    ("London, Greater London, England, GBR", "London, United Kingdom"),
    ("Reykjavík, Höfuðborgarsvæðið, ISL", "Reykjavík, Iceland"),
    ("Banff, AB, CAN", "Banff, Canada"),
    ("Mexico City, Ciudad De México, MEX", "Mexico City, Mexico"),
    ("San Pedro de Atacama, El Loa, Antofagasta, CHL", "San Pedro de Atacama, Chile"),
    ("Uluru, Northern Territory, AUS", "Uluru, Australia"),
    ("tbilisi, GEO", "Tbilisi, Georgia"),
    ("Tbilisi, Georgia", "Tbilisi, Georgia"),
    ("Singapore, SGP", "Singapore"),
    ("Tokyo, JPN", "Tokyo, Japan"),
    ("100 Mile House, BC, CAN", "100 Mile House, Canada"),
    # coordinates and nothing
    ("35.6800°, 139.7600°", "35.6800°, 139.7600°"),
    ("", ""),
])
def test_place_label(name, expected):
    assert place_label(name) == expected


@pytest.mark.parametrize("name, tz, expected", [
    ("Taltal", "America/Santiago", "Taltal, Chile"),
    ("Glenbrook", "Pacific/Auckland", "Glenbrook, New Zealand"),
    ("Paris, IDF", "Europe/Paris", "Paris, France"),
    ("Berlin, DE", "Europe/Berlin", "Berlin, Germany"),      # not Delaware
    ("Lake Tekapo, New Zealand / Aotearoa", "Pacific/Auckland", "Lake Tekapo, New Zealand"),
    ("Singapore, SGP", "Asia/Singapore", "Singapore"),
    ("San Juan, PRI", "America/Puerto_Rico", "San Juan, Puerto Rico"),
    ("Moab, UT", "America/Denver", "Moab, UT"),
    ("Sunset Campground", "America/Los_Angeles", "Sunset Campground"),
    ("Somewhere", "America/Denver", "Somewhere"),
    ("Somewhere", None, "Somewhere")])
def test_the_time_zone_settles_the_country(name, tz, expected):
    assert place_label(name, tz) == expected


@pytest.mark.parametrize("search", [
    "123 Main St, Springfield, IL", "123 main street", "4500B North Lake Shore Drive, Chicago",
    "Apt 4, 123 Main St, Springfield, IL", "123 Broadway, New York, NY", "4455 Broadway, Denver, CO",
    "N6W23001 Bluemound Rd", "One Main Street, Boston", "Hauptstraße 12, Berlin",
    "Hauptstraße 12, 10827 Berlin", "Calle Mayor 5, Madrid", "Via Roma 10, Firenze",
    "Rua Augusta 1500, São Paulo", "37 Rue Cler, 75007 Paris",
    "9 Wilderness Trl, Conifer, CO", "88 State Park Rd, Ithaca, NY", "45 Observatory Ave, Flagstaff",
    "Hauptstr. 12-14, Berlin", "Kirchgasse 3/5, Wien", "4/12 Smith St, Sydney", "Ringstrasse 5 B, Linz",
    "123 Overlook Pt, Atlanta, GA", "5 Observatory Sq, Boston", "12 Wilderness Run, Conifer, CO",
    "Apt 4 123 Main St, Springfield", "Unit 4/12 Smith St, Sydney"])
def test_street_addresses_are_recognized(search):
    assert is_street_address(search)


@pytest.mark.parametrize("search", [
    "Zion National Park, UT", "29 Palms, CA", "100 Mile House, BC", "5 Mile Lake, WA",
    "1000 Islands State Park, NY", "3 Sisters Wilderness, OR", "12 Apostles Marine Park, Victoria",
    "84767", "84767, Springdale, UT, USA", "Route 66, AZ", "Main Street, Park City",
    "Death Valley National Park, State Hwy 190, Death Valley, CA, 92328, USA", "Flat Rock, NC", ""])
def test_places_are_not_street_addresses(search):
    assert not is_street_address(search)
