#!/bin/sh
set -eu
cd "$(dirname "$0")"
if ! id holmes-monitor >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/holmes-gateway-monitor --shell /usr/sbin/nologin holmes-monitor
fi
install -d -m 0755 /opt/holmes-gateway-monitor
install -d -m 0750 -o root -g holmes-monitor /etc/holmes-gateway-monitor
install -d -m 0700 -o holmes-monitor -g holmes-monitor /var/lib/holmes-gateway-monitor
install -m 0644 monitor.py /opt/holmes-gateway-monitor/monitor.py
if [ ! -f /etc/holmes-gateway-monitor/monitor.env ]; then
    install -m 0600 monitor.env.example /etc/holmes-gateway-monitor/monitor.env
fi
python3 - <<'PY'
from pathlib import Path
destination = Path('/etc/holmes-gateway-monitor/monitor.env')
lines = destination.read_text().splitlines()
lines = [line for line in lines if not line.startswith(('HOLMES_CACHE_DIR=', 'HOLMES_CONFIG_DIR='))]
keys = {line.split('=', 1)[0] for line in lines if '=' in line}
for line in Path('monitor.env.example').read_text().splitlines():
    if '=' in line and line.split('=', 1)[0] not in keys:
        lines.append(line)
destination.write_text('\n'.join(lines) + '\n')
PY
python3 setup_usage_database.py
LITELLM_LOCAL_MODEL_COST_MAP=True /opt/holmesgpt-venv/bin/python generate_config.py /etc/holmes-gateway-monitor/holmes.json
chown root:holmes-monitor /etc/holmes-gateway-monitor/holmes.json
chmod 0640 /etc/holmes-gateway-monitor/holmes.json
install -m 0644 holmes-gateway-*.service holmes-gateway-*.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/holmes-gateway-collect.service /etc/systemd/system/holmes-gateway-notify.service /etc/systemd/system/holmes-gateway-collect.timer /etc/systemd/system/holmes-gateway-notify.timer
systemctl daemon-reload
systemctl start holmes-gateway-collect.service
systemctl enable --now holmes-gateway-collect.timer holmes-gateway-notify.timer
