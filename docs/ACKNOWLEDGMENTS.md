# Acknowledgments

## Development Assistance

This project was developed with substantial assistance from:
- **Claude** (Anthropic) — Core implementation, algorithms, architecture, and code generation
- **GitHub Copilot** (GitHub/Microsoft) — Code suggestions, refactoring, and implementation support

## Data Sources

### Weather Data
- **Open-Meteo**: Free weather forecast and historical climate data API
  - License: CC BY 4.0 (requires attribution)
  - Attribution: Link to https://open-meteo.com/ must be displayed where data is shown
  - https://open-meteo.com/

### Air Quality Data
- **WAQI (World Air Quality Index Project)**: real-time ground-station PM2.5/PM10 readings,
  used for a live haze cross-check against the forecast-driven Haze indicator (shown on the
  Night Timeline's "Now" row when a live reading crosses this app's own haze threshold)
  - License: free API use; attribution to the World Air Quality Index Project and the
    originating station/EPA required wherever the data is shown (station name is included
    inline where the reading appears)
  - https://waqi.info/

### Space Weather Data
- **NOAA Space Weather Prediction Center (SWPC)**: 3-day planetary Kp-index forecast and
  27-day outlook, used for the aurora visibility forecast (dipole geomagnetic-latitude
  viewline model in `aurora.py`)
  - License: public domain (U.S. Government work — no restrictions on use)
  - https://www.swpc.noaa.gov/

### Light Pollution Data
- **VIIRS Black Marble 2025**: Raw satellite radiance data from lightpollutionmap.info
- **Falchi World Atlas 2016**: World Atlas of Artificial Night Sky Brightness by Cinzano, Falchi, and Elvidge (GFZ Potsdam)
  - DOI: 10.5880.GFZ.1.4.2016.001
  - Reference: https://datapub.gfz-potsdam.de/

### Geospatial Data
- **Nominatim**: Reverse-geocoding and location name resolution, powered by OpenStreetMap contributors
  - https://nominatim.org/
  - Data licensed under ODbL
- **Overpass API**: OpenStreetMap query API used to fetch named protected and natural areas (national parks, wilderness areas, nature reserves) for the `--show-nearby` feature
  - https://overpass-api.de/
  - Data © OpenStreetMap contributors, licensed under ODbL
- **PAD-US 4.1 (Protected Areas Database of the United States)**: U.S. Geological Survey (USGS) national inventory of protected and conserved lands, used to build the DarkHours public-lands spatial index (`cache/darkhours_padus_h3.npz`)
  - Published by: U.S. Geological Survey Gap Analysis Project
  - Version: 4.1 (2023)
  - https://www.sciencebase.gov/catalog/item/652d4fc5d34e44db0e2ee45e
  - License: Public Domain (U.S. Government work — no restrictions on use)
- **HydroLAKES v1.0**: global lake polygons, used to build the lake mask (`cache/lake_mask.npz`, via `scripts/build_lake_mask.py`)
  - Messager, M.L., Lehner, B., Grill, G., Nedeva, I., Schmitt, O. (2016). *Estimating the volume and age of water stored in global lakes using a geo-statistical approach.* Nature Communications, 7, 13603
  - https://www.hydrosheds.org/products/hydrolakes
  - License: CC BY 4.0 (requires attribution)

### Astronomical Data
- **ESO/S. Brunier Milky Way panorama (GigaGalaxy Zoom, eso0932a)**: all-sky galactic-coordinate panorama used to build the sky dome's Milky Way band texture (`apps/web/public/mw.v2.png`, via `scripts/build_mw_texture.py`) and deep-sky image sprites (`apps/web/public/dso.v1.png`, via `scripts/build_dso_sprites.py`)
  - Credit: ESO/S. Brunier
  - License: CC BY 4.0 (requires attribution)
  - https://www.eso.org/public/images/eso0932a/
- **JPL Ephemeris (DE421)**: NASA Jet Propulsion Laboratory
- **HYG Star Database (v4.x)**: David Nash / Astronexus compilation of the Hipparcos, Yale Bright Star, and Gliese catalogs, used by `scripts/build_star_catalog.py` to build the web sky-dome star catalog (`apps/web/public/stars.v2.bin`) and by `scripts/build_constellations.py` for constellation figure star positions
  - https://github.com/astronexus/HYG-Database (now maintained at https://codeberg.org/astronexus/hyg)
  - License: CC BY-SA 4.0 (requires attribution)
- **Stellarium "modern" sky culture**: constellation stick figures and asterism lines (Hipparcos-numbered), used by `scripts/build_constellations.py` to build the web sky-dome figure overlay (`apps/web/public/constellations.v1.json`)
  - Stellarium's team: https://github.com/Stellarium/stellarium/tree/master/skycultures/modern
  - License: CC BY-SA 4.0 (requires attribution)
- **Celestrak**: Two-Line Element sets (TLEs) for ISS, Hubble Space Telescope, Tiangong, and Starlink satellites, used for satellite pass prediction
  - https://celestrak.org/
  - Data is freely available for non-commercial use; see https://celestrak.org/data/update-policy.php
- **Meteor shower ZHR decay model**: double-exponential (asymmetric log-linear) activity-profile decay rate constants (`b_rise`/`b_decline` in `targets.json`), used to model how a shower's ZHR falls off before/after its peak date. See [docs/TARGETS.md § Meteor Shower ZHR Decay Model](TARGETS.md#meteor-shower-zhr-decay-model) for the formula and per-shower caveats.
  - Moorhead, A., Blaauw, R., Moser, D., Campbell-Brown, M., Brown, P., Cooke, W. (2019). *Meteor Shower Forecasting in Near-Earth Space.* Journal of Spacecraft and Rockets / [arXiv:1904.06370](https://arxiv.org/abs/1904.06370), Table 5 (NASA Meteoroid Environment Office)
  - Egal, A. et al. (2020). *Activity of the η-Aquariid and Orionid meteor showers.* Astronomy & Astrophysics, 640, A58
  - Peak solar longitudes (`peak_solar_longitude`) from the [IMO 2027 Meteor Shower Calendar](https://www.imo.net/files/meteor-shower/cal2027.pdf), Table 5 (International Meteor Organization)

## Fonts

- **IBM Plex Sans**: used in the web app and the share picture (`apps/api/assets/`)
  - Copyright © 2017 IBM Corp., with Reserved Font Name "Plex"
  - License: SIL Open Font License 1.1
  - https://github.com/IBM/plex

## Python Dependencies

Runtime (`requirements.txt`):
- **skyfield** - Astronomical calculations (MIT License)
- **geopy** - Geocoding library (MIT License)
- **timezonefinder** - Timezone lookups (MIT License)
- **boto3** - AWS SDK (Apache 2.0)
- **global-land-mask** - Land/water masking (MIT License)
- **Pillow** - Draws the share picture (MIT-CMU License)
- **h3** - Uber H3 hexagonal spatial indexing (Apache 2.0)

Build-time only (`requirements-build.txt` — the runtime reads pure-numpy grid/index
files instead; see [RASTERIO_REPLACEMENT.md](RASTERIO_REPLACEMENT.md)):
- **rasterio** - GeoTIFF raster I/O when building the light-pollution grids (BSD License)
- **geopandas** - Geospatial data processing (BSD License)
- **pyarrow** - Apache Arrow columnar format / Parquet I/O (Apache 2.0)
- **osmium (pyosmium)** - OSM .pbf parsing for the POI index builder (BSD License)

## License

This project is licensed under the MIT License. See [LICENSE](../LICENSE) for details.

External data sources retain their original licenses as specified above.
