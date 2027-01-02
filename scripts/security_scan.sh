#!/usr/bin/env bash
# Repeatable security gate — SAST + dependency audit + container/secret/IaC scan.
#
#   pip install -r requirements-security.txt   # bandit, pip-audit, semgrep
#   scripts/security_scan.sh                    # Trivy runs from its Docker image
#
# Same checks the CI workflow runs (.github/workflows/security.yml). Exits non-zero
# if any check fails. Accepted findings are suppressed at their source with a
# documented reason (e.g. darkhours/_http.py: validated-egress urlopen).
set -uo pipefail
cd "$(dirname "$0")/.."

GITLEAKS_IMAGE="$(scripts/tool_image.sh gitleaks)" || exit 1
TRIVY_IMAGE="$(scripts/tool_image.sh trivy)" || exit 1

fail=0
run() {  # run "<label>" cmd...
  local label="$1"; shift
  echo ""; echo "=== $label ==="
  if "$@"; then echo "  PASS: $label"; else echo "  FAIL: $label"; fail=1; fi
}

# 1. Bandit — Python SAST (medium+ severity)
run "Bandit (SAST)" bandit -r darkhours apps -ll -q

# 2. pip-audit — known CVEs in the runtime (image) dependencies
# CVE-2026-137940: Pillow ImageMath, which this repo does not use. No fixed release yet;
# remove the exception when one ships.
run "pip-audit (deps)" pip-audit -r requirements-api.txt --ignore-vuln CVE-2026-137940

# 3. Semgrep — community python + security-audit + secrets rulesets
run "Semgrep (SAST)" semgrep --error -q --metrics off \
  --config p/python --config p/security-audit --config p/secrets \
  darkhours apps darkhours.py tripbuilder.py

# 4. gitleaks — secrets across the full git history (needs full clone / fetch-depth 0)
run "gitleaks (secret history)" docker run --rm -v "$PWD:/repo:ro" \
  "$GITLEAKS_IMAGE" git /repo --redact

# 5. Trivy (from its Docker image) — IaC misconfig + repo secrets + image CVEs
TRIVY=(docker run --rm -v "$PWD:/repo:ro" -w /repo "$TRIVY_IMAGE")
SKIP="--skip-dirs .venv,Sky,cdk.out,**/cdk.out,tools,.git"
run "Trivy (IaC/Dockerfile misconfig)" "${TRIVY[@]}" config --severity HIGH,CRITICAL --exit-code 1 -q $SKIP \
  --skip-files Dockerfile.tools .   # a version list, never built
run "Trivy (repo secrets)"             "${TRIVY[@]}" fs --scanners secret --exit-code 1 -q $SKIP .

if docker image inspect pynightsky-worker:latest >/dev/null 2>&1; then
  docker save pynightsky-worker:latest -o /tmp/_pns_scan.tar
  run "Trivy (image CVEs)" docker run --rm -v /tmp:/scan:ro -v "$PWD:/repo:ro" "$TRIVY_IMAGE" \
    image --input /scan/_pns_scan.tar --ignorefile /repo/.trivyignore \
    --severity HIGH,CRITICAL --exit-code 1 -q
  rm -f /tmp/_pns_scan.tar
else
  echo ""; echo "=== Trivy (image CVEs) ==="; echo "  SKIP: pynightsky-worker:latest not built locally (CI builds + scans it)"
fi

echo ""
[ "$fail" -eq 0 ] && echo "==> SECURITY SCAN PASSED" || echo "==> SECURITY SCAN FAILED"
exit "$fail"
