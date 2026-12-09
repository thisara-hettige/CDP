#!/bin/bash
# Usage:  ./start_node.sh [A|B|C|D]
# Run it from a terminal: sudo asks for your password once.
cd "$(dirname "$0")" || exit 1
NODE="$1"

echo "Switching on time sync..."
sudo timedatectl set-ntp true || echo "  (could not switch NTP on, continuing)"
sudo systemctl restart systemd-timesyncd 2>/dev/null || sudo systemctl restart chrony 2>/dev/null || true

echo "Waiting for the clock to sync (up to 30 s)..."
synced=no
for i in $(seq 1 30); do
    if [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = "yes" ]; then
        synced=yes
        break
    fi
    sleep 1
done

if [ "$synced" = "yes" ]; then
    echo "Clock is synchronised."
    timedatectl timesync-status 2>/dev/null | grep -E "Server|Offset"
    # offset in milliseconds (the value can end in us, ms or s)
    off_ms=$(timedatectl timesync-status 2>/dev/null | awk '/Offset:/ {
        v=$2; sub(/[+-]/, "", v);
        if (v ~ /us$/) { sub(/us$/, "", v); print v/1000 }
        else if (v ~ /ms$/) { sub(/ms$/, "", v); print v }
        else if (v ~ /s$/) { sub(/s$/, "", v); print v*1000 } }')
    if [ -n "$off_ms" ] && awk "BEGIN { exit !($off_ms > 50) }"; then
        echo "WARNING: this clock is still ${off_ms} ms off. The TDMA slots need every laptop within about 50 ms."
    fi
else
    echo "WARNING: the clock did NOT sync (no internet or NTP server reachable?)."
    echo "The TDMA slots need every laptop within about 50 ms of the others, otherwise nodes talk over each other."
    read -r -p "Start anyway? [y/N] " ans
    case "$ans" in
        y|Y) ;;
        *) echo "Aborted."; exit 1 ;;
    esac
fi

echo "Starting Chat Node..."
exec python3 chat_app.py ${NODE:+"$NODE"}
