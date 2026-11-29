#!/bin/sh
# Avahi announces the rooms to AirPlay. By default the container runs its own; with AVAHI=host
# it uses the host's, through /run/dbus and /run/avahi-daemon mounted from the host.
set -e
if [ "${AVAHI:-own}" = own ]; then
  mkdir -p /run/dbus
  rm -f /run/dbus/pid /run/avahi-daemon/pid
  dbus-daemon --system
  avahi-daemon --daemonize --no-chroot
  # the bridge checks for this socket
  i=0; while [ ! -S /run/avahi-daemon/socket ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
fi
exec python3 /opt/bridge/bridge.py "$@"
