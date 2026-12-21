#!/usr/bin/env bash
# Refresh the routable OSM POI index (cache/osm_pois.npz) from the latest Geofabrik state
# extracts. For each state: download → build → delete the .pbf. Then merge.
#
# One state at a time keeps disk use to the largest single extract and memory bounded (the
# parking step holds a file's node locations). Finished states are kept in Temp/poi_parts/,
# so a rerun after a failure continues where it stopped.
#
# Prereqs: pip install -r requirements-build.txt   (provides osmium + h3 + scipy)
# Usage:   scripts/update_pois.sh            # all states
#          scripts/update_pois.sh georgia    # build only these parts, no merge
#
# Source data © OpenStreetMap contributors, ODbL. See docs/OSM_POI_INDEX.md.
set -euo pipefail
cd "$(dirname "$0")/.."

BASE="${GEOFABRIK_US:-https://download.geofabrik.de/north-america/us}"
PARTS="Temp/poi_parts"
STATES="alabama alaska arizona arkansas california colorado connecticut delaware
district-of-columbia florida georgia hawaii idaho illinois indiana iowa kansas kentucky louisiana
maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska nevada
new-hampshire new-jersey new-mexico new-york north-carolina north-dakota ohio oklahoma oregon
pennsylvania rhode-island south-carolina south-dakota tennessee texas utah vermont virginia
washington west-virginia wisconsin wyoming"

mkdir -p "$PARTS"
PBF=""
trap '[ -z "$PBF" ] || rm -f "$PBF"' EXIT

for state in ${*:-$STATES}; do
  [ -f "$PARTS/$state.npz" ] && [ $# -eq 0 ] && { echo "$state: already built"; continue; }
  PBF="Temp/$state-latest.osm.pbf"
  echo "== $state"
  curl -L --fail --silent --show-error -o "$PBF" "$BASE/$state-latest.osm.pbf"
  .venv/bin/python scripts/osm_poi_builder.py "$PBF" --out "$PARTS/$state.npz"
  rm -f "$PBF"
done

[ $# -eq 0 ] || exit 0
.venv/bin/python scripts/osm_poi_builder.py --merge "$PARTS"/*.npz
rm -r "$PARTS"
echo "Done. Commit cache/osm_pois.npz to ship the refreshed index."
