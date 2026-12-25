#!/usr/bin/env bash
# CYC Chat Relay v2 — install as a systemd service (Debian/Ubuntu).
# Run as root from the directory containing relay.py + cyc-chat-relay.service:
#   sudo bash deploy.sh
# Idempotent: safe to re-run to upgrade relay.py (db is preserved).
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "error: run as root (sudo bash deploy.sh)" >&2
    exit 1
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR=/opt/cyc-chat-relay
STATE_DIR=/var/lib/cyc-chat-relay
SERVICE_USER=cyc-relay
PORT=28334

command -v python3 >/dev/null || { echo "error: python3 not found" >&2; exit 1; }
python3 - <<'PY'
import sys
if sys.version_info < (3, 8):
    sys.exit("error: Python 3.8+ required, found " + sys.version.split()[0])
PY

# Dedicated unprivileged user (no login shell, no home).
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
    echo "created system user $SERVICE_USER"
fi

install -d -o root -g root -m 0755 "$INSTALL_DIR"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$STATE_DIR"
install -o root -g root -m 0644 "$SRC_DIR/relay.py" "$INSTALL_DIR/relay.py"
install -o root -g root -m 0644 "$SRC_DIR/cyc-chat-relay.service" \
    /etc/systemd/system/cyc-chat-relay.service

# Open the port if ufw is present and active. Cloud security groups must be
# opened separately in the provider console (see README.md).
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow "$PORT/tcp" comment "CYC chat relay"
fi

systemctl daemon-reload
systemctl enable cyc-chat-relay.service
systemctl restart cyc-chat-relay.service
sleep 1
systemctl --no-pager --full status cyc-chat-relay.service || true

echo
echo "relay installed: $INSTALL_DIR/relay.py"
echo "database:        $STATE_DIR/relay.db"
echo "listening:       0.0.0.0:$PORT/tcp (check: ss -tlnp | grep $PORT)"
echo "logs:            journalctl -u cyc-chat-relay -f"
echo "IMPORTANT: also allow inbound TCP $PORT in your cloud security group /"
echo "           firewall, otherwise wallets cannot reach this relay."
