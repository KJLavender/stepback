#!/usr/bin/env bash
# Install (or update) the stepback guest agent into the base rootfs.
# New sessions started after this use vsock instead of SSH.
set -euo pipefail

DATA="${STEPBACK_DATA:-/root/stepback-data}"
BASE="$DATA/mnt/base"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
AGENT="$HERE/stepback/guest_agent.py"

mnt=$(mktemp -d)
mount -o loop "$BASE/rootfs.ext4" "$mnt"
trap 'umount "$mnt"; rmdir "$mnt"' EXIT

install -m 0755 "$AGENT" "$mnt/usr/local/sbin/stepback-agent"
cat > "$mnt/etc/systemd/system/stepback-agent.service" <<'EOF'
[Unit]
Description=stepback guest agent (vsock command channel)
After=local-fs.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/sbin/stepback-agent
Restart=always
RestartSec=0.2

[Install]
WantedBy=multi-user.target
EOF
mkdir -p "$mnt/etc/systemd/system/multi-user.target.wants"
ln -sf /etc/systemd/system/stepback-agent.service "$mnt/etc/systemd/system/multi-user.target.wants/stepback-agent.service"

sha256sum "$AGENT" | cut -d' ' -f1 > "$BASE/guest-agent.sha256"
echo "guest agent installed: $(cat "$BASE/guest-agent.sha256")"
