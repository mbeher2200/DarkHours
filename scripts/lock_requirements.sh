#!/usr/bin/env bash
# Regenerate requirements*.txt from requirements*.in. Needs Python 3.13.
#
#   pip install pip-tools
#   scripts/lock_requirements.sh              # keep current pins, apply .in edits
#   scripts/lock_requirements.sh --upgrade    # move every pin to its newest version
set -euo pipefail
cd "$(dirname "$0")/.."

lock() { pip-compile --quiet --generate-hashes --strip-extras --allow-unsafe "$@"; }

# pip-compile keeps the pins it finds in the output file. requirements-security.in covers
# nearly every package, so adding its pins to the others keeps shared ones on one version.
lock "$@" --output-file=requirements-security.txt requirements-security.in
for name in requirements requirements-api requirements-dev requirements-worker requirements-worker-image \
    requirements-wheel-build; do
  if [ $# -gt 0 ]; then : > "$name.txt"; fi     # --upgrade: drop the old pins
  cat requirements-security.txt >> "$name.txt"  # for a repeated package, the last pin wins
  lock --output-file="$name.txt" "$name.in"
done

lock "$@" --output-file=cdk/requirements.txt cdk/requirements.in
