#!/bin/sh
# Start the shared no-carrier wake receiver if it is not already running.
#
# The receiver itself (receiver.py) ships with no-carrier:
#   https://github.com/sdempsay/no-carrier  ->  scripts/receiver.py
# installed by scripts/install-receiver.sh, which puts it at
# ~/.local/bin/no-carrier-receiver.py next to this script and writes the
# config below. This wrapper only owns process startup on this host.
#
# HOST: the address the receiver binds. Default is loopback, which is
# right when the wake POST arrives from the same machine. Here the wake
# arrives through Nginx Proxy Manager running in Docker on this Pi: NPM
# forwards to the Pi's LAN IP, and a loopback-only bind refuses that
# connection. So HOST is pinned to the LAN IP NPM forwards to. If your
# proxy forwards to a different address, pin that one instead; if wakes
# POST directly to this host with no proxy in between, leave HOST unset
# (loopback) or set it to the interface the board can reach.
RECEIVER_CONFIG="$HOME/.config/no-carrier/receivers.json"
export RECEIVER_CONFIG
HOST=192.168.4.41
export HOST

pidfile="$HOME/.local/state/muse-receiver.pid"
log="$HOME/.local/state/muse-receiver.log"
if [ -f "$pidfile" ]; then
  pid=$(cat "$pidfile" 2>/dev/null || true)
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    exit 0
  fi
fi
mkdir -p "$HOME/.local/state"
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
py=$(command -v python3 || printf "/usr/bin/python3")
nohup "$py" "$dir/no-carrier-receiver.py" >>"$log" 2>&1 &
echo $! >"$pidfile"
