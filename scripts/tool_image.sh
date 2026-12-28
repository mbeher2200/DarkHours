#!/usr/bin/env bash
# Print the image reference for a name in Dockerfile.tools, e.g. scripts/tool_image.sh trivy
set -euo pipefail
awk -v name="$1" '$1 == "FROM" && $4 == name { print $2; found = 1 } END { exit !found }' \
  "$(dirname "$0")/../Dockerfile.tools" \
  || { echo "No image named '$1' in Dockerfile.tools" >&2; exit 1; }
