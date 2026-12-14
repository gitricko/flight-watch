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
  trap 'rm -rf "$tmp"' EXIT
  echo "downloading $url"
  case "$variant" in
    *windows*)
      curl -fL --retry 3 -o "$tmp/obscura.zip" "$url" || die "download failed"
      unzip -q "$tmp/obscura.zip" -d "$tmp"
      bin="$tmp/obscura.exe"
      ;;
    *)
      curl -fL --retry 3 -o "$tmp/obscura.tar.gz" "$url" || die "download failed"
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