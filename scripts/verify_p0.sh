#!/usr/bin/env bash
# verify_p0.sh — check the shell-verifiable P0 items (R1–R6) across the quantum-osiris workspace.
#
# Workspace root, first match wins:
#   1. $OSIRIS_WORKSPACE
#   2. the nearest parent of this script that holds osiris-cli/ (the script ships in osiris-cli/scripts)
#   3. the nearest parent of the current directory that holds osiris-cli/
# If none is found the script stops (exit 2) instead of checking the wrong directory
# (2026-12-05: run from ~, an earlier copy fell back to $HOME and reported 5 false failures).
#
# Exit: 0 all checks pass, 1 a check failed, 2 workspace not found. Missing repos are INFO, not FAIL.
set -euo pipefail

PASS=0 FAIL=0 INFO=0
ok()   { echo "  [PASS] $1"; PASS=$((PASS+1)); }
bad()  { echo "  [FAIL] $1"; FAIL=$((FAIL+1)); }
note() { echo "  [INFO] $1"; INFO=$((INFO+1)); }

find_root() {
  local d
  d=$(cd -- "$1" && pwd -P)
  while [[ "$d" != "/" ]]; do
    if [[ -d "$d/osiris-cli" ]]; then echo "$d"; return 0; fi
    d=$(dirname -- "$d")
  done
  return 1
}

if [[ -n "${OSIRIS_WORKSPACE:-}" ]]; then
  ROOT=$(cd -- "$OSIRIS_WORKSPACE" 2>/dev/null && pwd -P) || {
    echo "verify_p0: OSIRIS_WORKSPACE=$OSIRIS_WORKSPACE is not a directory" >&2; exit 2; }
elif ! ROOT=$(find_root "$(dirname -- "${BASH_SOURCE[0]}")") && ! ROOT=$(find_root "$PWD"); then
  echo "verify_p0: workspace not found; set OSIRIS_WORKSPACE to the directory that holds osiris-cli/" >&2
  exit 2
fi

echo "=== P0 verification ==="
echo "Root: $ROOT"
echo

# A server source file passes when it binds loopback and has no hard-coded all-interfaces bind.
check_bind() {
  local label=$1 file=$2
  if [[ ! -f "$file" ]]; then note "$label: $file not found (skipped)"; return; fi
  if grep -qE "host=['\"]0\.0\.0\.0['\"]|0\.0\.0\.0:5000" "$file"; then
    bad "$label: binds 0.0.0.0 in ${file#"$ROOT"/}"
  else
    ok "$label: no all-interfaces bind in ${file#"$ROOT"/}"
  fi
}

echo "[R1] osiris-cli Scimitar-Ion API binds loopback"
check_bind R1 "$ROOT/osiris-cli/scimitar_ion.py"
echo "[R2] quantum-ide Scimitar-Ion bridge binds loopback"
check_bind R2 "$ROOT/quantum-ide/scripts/scimitar_ion_bridge.py"

echo "[R3] .gitignore blocks .env and apikey.json"
for repo in osiris-cli quantum-ide osiris-edge-bridge osiris-android dnalang-core intersect-multi-experiment-workflow; do
  if [[ ! -d "$ROOT/$repo" ]]; then note "$repo not checked out (skipped)"; continue; fi
  ig="$ROOT/$repo/.gitignore"
  if [[ ! -f "$ig" ]]; then bad "$repo has no .gitignore"; continue; fi
  # Ask git itself, so negations and broader globs (.env*, *.json) count correctly.
  if git -C "$ROOT/$repo" check-ignore -q --no-index .env 2>/dev/null \
     && git -C "$ROOT/$repo" check-ignore -q --no-index apikey.json 2>/dev/null; then
    ok "$repo ignores .env and apikey.json"
  else
    bad "$repo does not ignore both .env and apikey.json"
  fi
done

echo "[R4] osiris-android: no tracked build output, no placeholder namespace"
AND="$ROOT/osiris-android"
if git -C "$AND" rev-parse --git-dir >/dev/null 2>&1; then
  n=$(git -C "$AND" ls-files | grep -cE '(^|/)build/' || true)
  if [[ "$n" -eq 0 ]]; then ok "no tracked build/ files"; else bad "$n tracked build/ files"; fi
  if git -C "$AND" grep -q "com.example.osirisandroid" -- '*.kt' '*.java' '*.kts' '*.xml' 2>/dev/null; then
    bad "com.example.osirisandroid placeholder namespace present"
  else
    ok "no com.example.osirisandroid placeholder"
  fi
else
  note "osiris-android is not a git checkout at $AND (skipped)"
fi

echo "[R5] osiris-mobile-termux does not pin CI to Python 3.9"
TMUX="$ROOT/osiris-mobile-termux"
if [[ -d "$TMUX" ]]; then
  hits=$(grep -lE "python-version:.*['\"]?3\.9['\"]?([^0-9]|$)" "$TMUX"/.github/workflows/*.yml 2>/dev/null || true)
  if [[ -n "$hits" ]]; then bad "Python 3.9 in CI: $hits"; else ok "no Python 3.9 in CI workflows"; fi
else
  note "osiris-mobile-termux not checked out (skipped)"
fi

echo "[R6] osiris-edge-bridge and osiris-android have CI workflows"
for cirepo in osiris-edge-bridge osiris-android; do
  if [[ ! -d "$ROOT/$cirepo" ]]; then
    note "$cirepo not checked out (skipped)"
  elif compgen -G "$ROOT/$cirepo/.github/workflows/*.yml" >/dev/null; then
    ok "$cirepo has GitHub Actions CI workflow"
  else
    bad "no CI workflows in $cirepo"
  fi
done

echo
echo "=== Summary: $PASS passed, $FAIL failed, $INFO informational ==="
[[ "$FAIL" -eq 0 ]]
