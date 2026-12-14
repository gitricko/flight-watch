#!/usr/bin/env bash
# deps-check.sh - read-only dependency freshness report for Obscura.
#
# Compares the OBSCURA_VERSION pinned in tools/install-obscura.sh against the
# newest GitHub release tag of the Obscura repo, and prints a JSON report.
# Never writes, never downloads binaries, never opens a PR.
#
# Usage: tools/deps-check.sh [--offline]
#   --offline  skip the network query ("latest" => null).
# Gating contract: exits 1 when an update exists, 0 otherwise (including
# offline and upstream-query-failure, which report latest=null so a token
# budget is never burned on a probe that cannot answer).
#
# When this reports an update: bump OBSCURA_VERSION in
# tools/install-obscura.sh AND update the pinned SHA-256 hashes there
# (the release ships a SHA256SUMS file listing every asset hash).
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
INSTALLER="$SCRIPT_DIR/install-obscura.sh"

OFFLINE=0
for arg in "$@"; do
  case "$arg" in
    --offline) OFFLINE=1 ;;
    *) echo "usage: deps-check.sh [--offline]" >&2; exit 2 ;;
  esac
done

[ -f "$INSTALLER" ] || { echo "deps-check: missing $INSTALLER" >&2; exit 1; }

# Parse the pin and the repo straight out of the installer: one source of
# truth, no duplicated version string to drift.
PINNED="$(sed -n 's/^OBSCURA_VERSION="${OBSCURA_VERSION:-\([^}]*\)}".*/\1/p' "$INSTALLER" | head -n1)"
REPO_LINE="$(sed -n 's/^REPO="\([^"]*\)"$/\1/p' "$INSTALLER" | head -n1)"
[ -n "$PINNED" ] || { echo "deps-check: could not parse OBSCURA_VERSION from $INSTALLER" >&2; exit 1; }
[ -n "$REPO_LINE" ] || { echo "deps-check: could not parse REPO from $INSTALLER" >&2; exit 1; }

python3 - "$PINNED" "$REPO_LINE" "$OFFLINE" <<'PY'
import json, re, sys, urllib.request
from urllib.error import HTTPError, URLError

pinned, repo, offline = sys.argv[1], sys.argv[2], sys.argv[3] == "1"

def semver_tuple(v):
    """Normalize 'v1.2.3' -> (1,2,3) for comparison. None if unparsable."""
    s = str(v).lstrip("v").strip()
    try:
        return tuple(int(x) for x in re.split(r"[.]", s)[:3])
    except (ValueError, TypeError, AttributeError):
        return None

def fetch_latest_release(repo):
    """Newest GitHub release tag for repo. None on any failure."""
    if offline:
        return None
    url = f"https://api.github.com/repos/{repo}/releases?per_page=20"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "flightwatch-deps-check/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            releases = json.loads(resp.read().decode())
    except (URLError, HTTPError, json.JSONDecodeError, OSError, ValueError):
        return None
    if not isinstance(releases, list):
        return None
    tags = [r.get("tag_name", "") for r in releases if isinstance(r, dict) and not r.get("draft")]
    parsed = [(semver_tuple(t), t) for t in tags if semver_tuple(t) is not None]
    if not parsed:
        return None
    parsed.sort(key=lambda x: x[0], reverse=True)
    return parsed[0][1]

latest = fetch_latest_release(repo)

update_available = None
if latest is not None:
    c, l = semver_tuple(pinned), semver_tuple(latest)
    if c is not None and l is not None:
        update_available = l > c

report = {
    "dependency": "obscura",
    "repo": repo,
    "pinned": pinned,
    "latest": latest,
    "update_available": update_available,
    "offline": offline,
}
print(json.dumps(report, indent=2))

# Gating contract: exit 1 only when an update provably exists.
sys.exit(1 if update_available else 0)
PY