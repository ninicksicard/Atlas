#!/usr/bin/env bash
# peer-setup.sh — make this machine a Project Atlas sync peer.
#
# Run it on the NEW device, as your normal user (never with sudo). It installs
# Syncthing 2.x under $HOME, starts it as a systemd *user* unit, introduces the
# machine to the Atlas host, and configures it to accept whatever Atlas offers
# from then on. Nothing outside $HOME is touched and no root is required.
#
#   ./peer-setup.sh                                  # uses http://192.0.2.187:8765
#   ./peer-setup.sh --atlas http://atlas.local:8765
#   ./peer-setup.sh --name peer-workshop --folder ~/Projects
#   ./peer-setup.sh --status
#   ./peer-setup.sh --uninstall
#
# What it does, in order:
#   1. finds the Syncthing daemon (or installs the same 2.x line the host runs)
#   2. reads its device ID and API key
#   3. adds the Atlas host as a device with Auto Accept on
#   4. sets the default folder Auto Accept should use
#   5. tells the Atlas host "I am here" so its UI can offer a one-click Pair
#
# The pair is then finalised from the Atlas side: a device that cannot reach
# this machine on port 22000 (a firewall, usually) can still reach the Atlas
# port, so Atlas keeps the address and dials outwards.

set -euo pipefail

ATLAS="${ATLAS_URL:-http://192.0.2.187:8765}"
NAME="$(hostname 2>/dev/null || echo "atlas-peer")"
FOLDER="${ATLAS_FOLDER:-$HOME/Projects}"
GUI="${SYNCTHING_GUI:-127.0.0.1:8384}"
VERSION="${SYNCTHING_VERSION:-v2.1.7}"

BIN_DIR="$HOME/.local/bin"
STATE_DIR="$HOME/.local/state/syncthing"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/syncthing.service"

say()  { printf '  %s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

usage() { sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

MODE="setup"
while [ $# -gt 0 ]; do
  case "$1" in
    --atlas)   ATLAS="${2:?--atlas needs a URL}"; shift 2 ;;
    --name)    NAME="${2:?--name needs a value}"; shift 2 ;;
    --folder)  FOLDER="${2:?--folder needs a path}"; shift 2 ;;
    --gui)     GUI="${2:?--gui needs host:port}"; shift 2 ;;
    --status)  MODE="status"; shift ;;
    --uninstall) MODE="uninstall"; shift ;;
    -h|--help) usage ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
done

ATLAS="${ATLAS%/}"
API="http://$GUI"

# -- prerequisites -----------------------------------------------------------

[ "$(id -u)" -eq 0 ] && die "run this as your user, not root (it installs into \$HOME)"
have curl || die "curl is required"
have tar  || die "tar is required"
have python3 || die "python3 is required (Atlas itself is Python)"
command -v systemctl >/dev/null 2>&1 || die "systemd is required"

HAS_USER_SYSTEMD=0
if systemctl --user show-environment >/dev/null 2>&1; then HAS_USER_SYSTEMD=1; fi

# -- helpers -----------------------------------------------------------------

read_key() {
  local path
  for path in "$STATE_DIR/config.xml" "$HOME/.config/syncthing/config.xml"; do
    if [ -f "$path" ]; then
      sed -n 's:.*<apikey>\(.*\)</apikey>.*:\1:p' "$path" | head -1
      return 0
    fi
  done
  return 1
}

api() {  # api METHOD PATH [JSON]
  local method="$1" path="$2" body="${3:-}"
  local key; key="$(read_key)" || die "no Syncthing API key found (looked in $STATE_DIR/config.xml)"
  if [ -n "$body" ]; then
    curl -fsS -X "$method" -H "X-API-Key: $key" -H 'Content-Type: application/json' \
      --data "$body" "$API$path"
  else
    curl -fsS -X "$method" -H "X-API-Key: $key" "$API$path"
  fi
}

health() { curl -fsS -o /dev/null 2>/dev/null "http://$GUI/rest/noauth/health"; }

own_id() { api GET /rest/system/status | python3 -c 'import json,sys;print(json.load(sys.stdin)["myID"])'; }

local_ip() {  # the address the Atlas host will see
  local host="${ATLAS#*://}"; host="${host%%:*}"
  ip -4 route get "$host" 2>/dev/null | awk '{for(i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -1
}

# -- install -----------------------------------------------------------------

install_daemon() {
  local arch url tmp src
  case "$(uname -m)" in
    x86_64|amd64)   arch=amd64 ;;
    aarch64|arm64)  arch=arm64 ;;
    armv7l|armv6l)  arch=arm ;;
    *) die "unsupported architecture: $(uname -m)" ;;
  esac

  mkdir -p "$BIN_DIR" "$STATE_DIR" "$UNIT_DIR"

  if [ -x "$BIN_DIR/syncthing" ] && "$BIN_DIR/syncthing" --version 2>/dev/null | grep -q "syncthing v2"; then
    say "syncthing already in $BIN_DIR ($("$BIN_DIR/syncthing" --version | head -1))"
    return
  fi

  url="https://github.com/syncthing/syncthing/releases/download/$VERSION/syncthing-linux-$arch-$VERSION.tar.gz"
  tmp="$(mktemp -d)"
  say "downloading $VERSION ($arch)…"
  if ! curl -fsSL --retry 3 -o "$tmp/st.tgz" "$url"; then
    rm -rf "$tmp"
    die "download failed: $url"
  fi
  tar -xzf "$tmp/st.tgz" -C "$tmp" || { rm -rf "$tmp"; die "cannot unpack the archive"; }
  src="$tmp/syncthing-linux-$arch-$VERSION/syncthing"
  [ -x "$src" ] || { rm -rf "$tmp"; die "unexpected archive layout"; }
  install -m 0755 "$src" "$BIN_DIR/syncthing"
  rm -rf "$tmp"
  say "installed $("$BIN_DIR/syncthing" --version | head -1)"
}

write_unit() {
  mkdir -p "$UNIT_DIR"
  if [ -f "$UNIT" ]; then
    say "unit already present: $UNIT"
    return
  fi
  cat > "$UNIT" <<UNIT
[Unit]
Description=Syncthing (Project Atlas peer)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# --no-restart: systemd supervises, so an in-process restart would only fight it.
ExecStart=%h/.local/bin/syncthing serve --home=%h/.local/state/syncthing \
  --no-browser --gui-address=$GUI --no-restart
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
  say "wrote $UNIT"
}

start_daemon() {
  [ "$HAS_USER_SYSTEMD" -eq 1 ] || die "no user systemd session; start Syncthing yourself and re-run with --gui"
  systemctl --user daemon-reload
  systemctl --user enable --now syncthing.service >/dev/null 2>&1 || die "cannot start syncthing.service"
  for _ in $(seq 1 40); do health && break; sleep 0.5; done
  health || die "the daemon did not come up on $GUI (systemctl --user status syncthing)"
  say "daemon running on $GUI"
}

# -- configure ---------------------------------------------------------------

configure() {
  local id ip key host_json host_id body
  id="$(own_id)"
  ip="$(local_ip)"
  [ -n "$ip" ] || ip="$(hostname -I 2>/dev/null | awk '{print $1}')"

  host_json="$(curl -fsS --max-time 8 "$ATLAS/api/sync")" \
    || die "cannot reach Atlas at $ATLAS — check the URL and that Atlas is running"
  host_id="$(printf '%s' "$host_json" | python3 -c 'import json,sys;print(json.load(sys.stdin)["my_id"])')" \
    || die "Atlas answered without a device id"

  # Name this device so it is recognisable in the Atlas picker.
  body="$(python3 - "$id" "$NAME" <<'PY'
import json, sys
print(json.dumps({"deviceID": sys.argv[1], "name": sys.argv[2], "paused": False}))
PY
)"
  if api GET "/rest/config/devices/$id" >/dev/null 2>&1; then
    api PATCH "/rest/config/devices/$id" "$body" >/dev/null || true
  fi

  # The Atlas host: known here, Auto Accept on, so shares land by themselves.
  local host_addr="${ATLAS#*://}"; host_addr="${host_addr%%/*}"; host_addr="${host_addr%%:*}"
  local device_body
  device_body="$(python3 - "$host_id" "$host_addr" <<'PY'
import json, sys
print(json.dumps({
    "deviceID": sys.argv[1],
    "name": "atlas-host",
    "addresses": ["tcp://%s:22000" % sys.argv[2], "dynamic"],
    "autoAcceptFolders": True,
    "paused": False,
}))
PY
)"
  api POST /rest/config/devices "$device_body" >/dev/null \
    || die "cannot add the Atlas device to this Syncthing"
  say "Atlas host $host_id is known here, Auto Accept is on"

  mkdir -p "$FOLDER"
  local folder_body
  folder_body="$(api GET /rest/config/defaults/folder \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); d["path"]=sys.argv[1]; print(json.dumps(d))' "$FOLDER")"
  api PUT /rest/config/defaults/folder "$folder_body" >/dev/null \
    || die "cannot set the default folder to $FOLDER"
  say "accepted folders will land in $FOLDER"

  # Announce. Atlas only records the request; a human presses Pair.
  local hello_body
  hello_body="$(python3 - "$id" "$NAME" "$ip" <<'PY'
import json, sys
print(json.dumps({"id": sys.argv[1], "name": sys.argv[2], "address": sys.argv[3]}))
PY
)"
  if curl -fsS -o /dev/null -X POST -H 'Content-Type: application/json' \
       --data "$hello_body" "$ATLAS/api/sync/hello"; then
    say "announced this device to Atlas"
  else
    say "could not announce to Atlas (it may be an older build) — pair by ID instead"
  fi

  printf '\n%s\n' "----------------------------------------------------------------"
  printf '  device name : %s\n' "$NAME"
  printf '  device id   : %s\n' "$id"
  printf '  address     : %s:22000\n' "${ip:-?}"
  printf '  accept into : %s\n' "$FOLDER"
  printf '%s\n\n' "----------------------------------------------------------------"
  printf 'Next: open Atlas on the host, pick any project, and press "Pair"\n'
  printf 'next to %s in the "On another device" section.\n' "$NAME"
}

# -- modes -------------------------------------------------------------------

status() {
  if [ -x "$BIN_DIR/syncthing" ]; then
    say "$("$BIN_DIR/syncthing" --version | head -1)"
  else
    say "no syncthing in $BIN_DIR"
  fi
  if health; then say "daemon: up on $GUI"; else say "daemon: DOWN ($GUI)"; fi
  if [ "$HAS_USER_SYSTEMD" -eq 1 ]; then
    say "service: $(systemctl --user is-active syncthing.service 2>/dev/null || true)"
  fi
  if health; then
    say "device id: $(own_id)"
    api GET /rest/config/devices | python3 -c '
import json, sys
for item in json.load(sys.stdin):
    print("  device: %-20s %s" % (item.get("name") or "?", item.get("deviceID", "")[:7]))
'
    api GET /rest/config/folders | python3 -c '
import json, sys
rows = json.load(sys.stdin)
print("  folders: %d" % len(rows))
for item in rows:
    print("    %-24s %s" % (item.get("label") or item.get("id"), item.get("path")))
'
  fi
}

uninstall() {
  if [ "$HAS_USER_SYSTEMD" -eq 1 ] && [ -f "$UNIT" ]; then
    systemctl --user disable --now syncthing.service >/dev/null 2>&1 || true
    rm -f "$UNIT"
    systemctl --user daemon-reload || true
    say "service removed"
  fi
  [ -x "$BIN_DIR/syncthing" ] && rm -f "$BIN_DIR/syncthing" && say "binary removed"
  say "state kept in $STATE_DIR (delete it by hand to forget this device)"
}

setup() {
  step "Syncthing"
  if health; then
    say "a daemon already answers on $GUI — using it"
  else
    install_daemon
    write_unit
    start_daemon
  fi
  [ -n "$(read_key || true)" ] || die "no API key in $STATE_DIR/config.xml"

  step "Atlas"
  configure
}

case "$MODE" in
  status)    status ;;
  uninstall) uninstall ;;
  *)         setup ;;
esac
