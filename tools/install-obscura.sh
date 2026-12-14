#!/usr/bin/env bash
# Install Obscura (h4ckf0r0day/obscura, Apache-2.0) - flightwatch's default
# browser transport. The binary is a project dependency, never committed:
# this script downloads the pinned release for the host arch, verifies it
# runs, and can start the CDP server the transport connects to.
#
# Usage:
#   tools/install-obscura.sh install   # download + verify (default)
#   tools/install-obscura.sh serve     # start `obscura serve --stealth`
#   tools/install-obscura.sh path      # print the installed binary path
#
# Version pinning: each pinned release variant has its SHA-256 hash pinned in
# EXPECTED_SHA256 below (computed from the official release assets, which
# match the upstream SHA256SUMS file). The installer refuses to install a
# download whose hash does not match. Bumping OBSCURA_VERSION therefore
# REQUIRES adding the new release's hashes to EXPECTED_SHA256 - the version
# check alone cannot detect a tampered or corrupted binary. Use
# tools/deps-check.sh to learn when a newer release exists.
#
# Environment:
#   OBSCURA_VERSION   pinned version to install (default 0.2.9)
#   OBSCURA_HOME      install directory (default <repo>/.tools/obscura)
#   OBSCURA_PORT      CDP port for `serve` (default 9333)
#   OBSCURA_PROXY     optional proxy for `serve`, e.g.
#                     socks5://user:pass@host:port (a residential endpoint).
#                     Passed on the command line only - never committed.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OBSCURA_VERSION="${OBSCURA_VERSION:-0.2.9}"
OBSCURA_HOME="${OBSCURA_HOME:-$REPO_ROOT/.tools/obscura}"
OBSCURA_PORT="${OBSCURA_PORT:-9333}"
REPO="h4ckf0r0day/obscura"

die() { echo "install-obscura: $*" >&2; exit 1; }

host_variant() {
  local os arch
  case "$(uname -s)" in
    Linux)  os=linux ;;
    Darwin) os=macos ;;
    *) die "unsupported OS: $(uname -s)" ;;
  esac
  case "$(uname -m)" in
    aarch64|arm64) arch=aarch64 ;;
    x86_64|amd64)  arch=x86_64 ;;
    *) die "unsupported arch: $(uname -m)" ;;
  esac
  # The stealth build carries the fingerprint/TLS impersonation the Google
  # consent wall needs; that is the variant flightwatch runs.
  echo "${arch}-${os}-stealth"
}

asset_url() {
  local variant="$1"
  case "$variant" in
    *windows*) echo "https://github.com/${REPO}/releases/download/v${OBSCURA_VERSION}/obscura-${variant}.zip" ;;
    *)         echo "https://github.com/${REPO}/releases/download/v${OBSCURA_VERSION}/obscura-${variant}.tar.gz" ;;
  esac
}

asset_os() {
  case "$(uname -s)" in
    Linux)  echo linux ;;
    Darwin) echo macos ;;
    *)      die "unsupported OS: $(uname -s)" ;;
  esac
}

# SHA-256 of each official v0.2.9 release asset (matches the release's
# SHA256SUMS file). Keyed by variant; a variant missing here means the pin
# was not updated for that release - see the version-pinning note above.
EXPECTED_SHA256=(
  "obscura-aarch64-$(asset_os)-stealth.tar.gz|9095f97a6d6c6dfed88a95bc8ee2eb91d2a7d002dbe9f25d64d511a7cc7657ea"
  "obscura-x86_64-$(asset_os)-stealth.tar.gz|4404ed0ca6f96152a1f57aae2dc3dd41e138da16ac5182d03cdec97a2de28d2f"
  "obscura-x86_64-windows-stealth.zip|be01f311fa7cd534d1d3eee4233868f856d3d24238d9f44f4a5c6a0a09b61646"
)

expected_sha256() {
  # Echo the pinned hash for an asset filename; non-zero if the variant
  # has no pinned hash (OBSCURA_VERSION was bumped without updating them).
  local asset="$1" entry key value
  for entry in "${EXPECTED_SHA256[@]}"; do
    key="${entry%%|*}"; value="${entry#*|}"
    if [ "$key" = "$asset" ]; then echo "$value"; return 0; fi
  done
  return 1
}

verify_sha256() {
  # Die unless the file's SHA-256 matches the pinned hash for the release
  # asset it was downloaded as ($2; the local name alone is not enough).
  local file="$1" asset="$2" expected actual
  expected="$(expected_sha256 "$asset")" \
    || die "no pinned SHA-256 for $asset (OBSCURA_VERSION=${OBSCURA_VERSION}); update EXPECTED_SHA256 in tools/install-obscura.sh for this release"
  actual="$(sha256sum "$file" | awk '{print $1}')"
  if [ "$actual" != "$expected" ]; then
    die "SHA-256 mismatch for $asset: got $actual, expected $expected (refusing to install a tampered or corrupted download)"
  fi
}

do_install() {
  local variant url tmp bin
  variant="$(host_variant)"
  url="$(asset_url "$variant")"
  mkdir -p "$OBSCURA_HOME"

  # Reuse the install when the pinned version is already there and runs.
  if [ -x "$OBSCURA_HOME/obscura" ] && "$OBSCURA_HOME/obscura" --version 2>/dev/null | grep -q "$OBSCURA_VERSION"; then
    echo "obscura $OBSCURA_VERSION already installed at $OBSCURA_HOME/obscura"
    return 0
  fi

  tmp="$(mktemp -d)"
  trap '[ -n "${tmp:-}" ] && rm -rf "$tmp" || true' EXIT
  echo "downloading $url"
  case "$variant" in
    *windows*)
      curl -fL --retry 3 -o "$tmp/obscura.zip" "$url" || die "download failed"
      verify_sha256 "$tmp/obscura.zip" "obscura-${variant}.zip"
      unzip -q "$tmp/obscura.zip" -d "$tmp"
      bin="$tmp/obscura.exe"
      ;;
    *)
      curl -fL --retry 3 -o "$tmp/obscura.tar.gz" "$url" || die "download failed"
      verify_sha256 "$tmp/obscura.tar.gz" "obscura-${variant}.tar.gz"
      tar -xzf "$tmp/obscura.tar.gz" -C "$tmp"
      bin="$tmp/obscura"
      ;;
  esac
  [ -x "$bin" ] || bin="$tmp/obscura-worker"
  [ -f "$bin" ] || die "archive did not contain the obscura binary"

  install -m 755 "$bin" "$OBSCURA_HOME/obscura"
  # The release ships an obscura-worker alongside; keep it next to the binary.
  [ -f "$tmp/obscura-worker" ] && install -m 755 "$tmp/obscura-worker" "$OBSCURA_HOME/obscura-worker"

  local version
  version="$("$OBSCURA_HOME/obscura" --version 2>/dev/null || true)"
  echo "$version" | grep -q "$OBSCURA_VERSION" \
    || die "installed binary reports '$version', expected $OBSCURA_VERSION"
  echo "installed obscura $OBSCURA_VERSION at $OBSCURA_HOME/obscura"
  echo "start the CDP server with: $0 serve   (or: $OBSCURA_HOME/obscura serve --stealth --port $OBSCURA_PORT)"
}

do_serve() {
  local bin="$OBSCURA_HOME/obscura"
  [ -x "$bin" ] || { do_install; bin="$OBSCURA_HOME/obscura"; }
  local proxy_args=() proxy_display="${OBSCURA_PROXY:-}"
  if [ -n "${OBSCURA_PROXY:-}" ]; then
    proxy_args=(--proxy "$OBSCURA_PROXY")
    if [[ "$proxy_display" == *://*@* ]]; then
      proxy_display="${proxy_display%%://*}://<redacted>@${proxy_display##*@}"
    elif [[ "$proxy_display" == *@* ]]; then
      proxy_display="<redacted>@${proxy_display##*@}"
    fi
    echo "starting obscura serve --stealth --port $OBSCURA_PORT via proxy $proxy_display (CDP: http://127.0.0.1:$OBSCURA_PORT)" >&2
  else
    echo "starting obscura serve --stealth --port $OBSCURA_PORT (CDP: http://127.0.0.1:$OBSCURA_PORT)" >&2
  fi
  exec "$bin" serve --stealth --port "$OBSCURA_PORT" ${proxy_args[@]+"${proxy_args[@]}"}
}

case "${1:-install}" in
  install) do_install ;;
  serve)   do_serve ;;
  path)    echo "$OBSCURA_HOME/obscura" ;;
  *) die "unknown command: $1 (install|serve|path)" ;;
esac