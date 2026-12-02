#!/bin/bash
# Install the unit files in deploy/units and switch services on or off as listed in
# deploy/services.conf. With "restart", also restart every service that is on.
set -uo pipefail
cd /root/btc5m || exit 1

changed=0
for f in deploy/units/*.service deploy/units/*.timer; do
    [ -e "$f" ] || continue
    dest="/etc/systemd/system/$(basename "$f")"
    if ! cmp -s "$f" "$dest"; then
        cp "$f" "$dest"
        echo "installed $(basename "$f")"
        changed=1
    fi
done
[ "$changed" = 1 ] && systemctl daemon-reload

while read -r unit state _; do
    case "$unit" in ''|\#*) continue ;; esac
    if [ "$state" = "off" ]; then
        if systemctl is-enabled -q "$unit" 2>/dev/null || systemctl is-active -q "$unit"; then
            systemctl disable --now -q "$unit" && echo "switched off $unit"
        fi
    else
        systemctl is-enabled -q "$unit" 2>/dev/null || { systemctl enable -q "$unit" && echo "enabled $unit"; }
        case "$unit" in
            *.timer) systemctl start "$unit" ;;
            *) if [ "${1:-}" = "restart" ] && [ "$unit" != "btc5m-update.service" ]; then
                   systemctl restart "$unit" && echo "restarted $unit"
               else
                   systemctl start "$unit"
               fi ;;
        esac
    fi
done < deploy/services.conf
