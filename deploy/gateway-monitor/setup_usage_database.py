#!/usr/bin/env python3
"""Provision a read-only error-log view and dedicated local PostgreSQL login."""
import os
from pathlib import Path
import re
import secrets
import subprocess


def admin_query(sql):
    result = subprocess.run(["runuser", "-u", "postgres", "--", "psql", "-X", "-q", "-t", "-A", "-d", "xyy_ai_gateway", "-v", "ON_ERROR_STOP=1"], input=sql, capture_output=True, text=True, timeout=30)
    if result.returncode:
        # Do not echo SQL or secrets on a failed provisioning run.
        raise RuntimeError("PostgreSQL monitoring-view provisioning failed")
    return result.stdout.strip()


path = Path("/etc/holmes-gateway-monitor/monitor.env")
lines = path.read_text().splitlines()
settings = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
password = settings.get("USAGE_LOG_DB_PASSWORD")
exists = admin_query("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='holmes_usage_monitor');") == "t"
if exists and not password:
    raise RuntimeError("Monitoring role exists without matching local credentials; refusing to change it")
if not password:
    password = secrets.token_urlsafe(32)
if not re.fullmatch(r"[A-Za-z0-9_-]{32,}", password):
    raise ValueError("Unexpected monitoring password format")
create_role = "" if exists else "CREATE ROLE holmes_usage_monitor LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;"
admin_query(f"""
BEGIN;
{create_role}
ALTER ROLE holmes_usage_monitor WITH LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{password}';
ALTER ROLE holmes_usage_monitor SET default_transaction_read_only = on;
ALTER ROLE holmes_usage_monitor SET statement_timeout = '5s';
ALTER ROLE holmes_usage_monitor SET lock_timeout = '1s';
CREATE SCHEMA IF NOT EXISTS holmes_monitor AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA holmes_monitor FROM PUBLIC;
CREATE OR REPLACE VIEW holmes_monitor.usage_errors WITH (security_barrier = true) AS
  SELECT l.id, l.created_at, l.user_id, l.username, l.model_name,
    l.channel_id, COALESCE(c.name,l.channel_name,'') AS channel_name,
    l.\"group\" AS request_group, l.request_id, l.upstream_request_id,
    l.content, l.use_time, l.is_stream
  FROM public.logs l LEFT JOIN public.channels c ON c.id=l.channel_id
  WHERE l.type=5;
REVOKE ALL ON holmes_monitor.usage_errors FROM PUBLIC;
GRANT CONNECT ON DATABASE xyy_ai_gateway TO holmes_usage_monitor;
GRANT USAGE ON SCHEMA holmes_monitor TO holmes_usage_monitor;
GRANT SELECT ON holmes_monitor.usage_errors TO holmes_usage_monitor;
COMMIT;
""")
updates = {"USAGE_LOG_DB_PASSWORD": password, "MONITOR_SOURCE": "usage_errors", "ANALYSIS_ENABLED": "false", "INTBOOK_BALANCE_ENABLED": "false"}
lines = [line for line in lines if line.split("=", 1)[0] not in updates]
lines += [key + "=" + value for key, value in updates.items()]
temporary = path.with_suffix(".env.tmp")
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as stream:
    stream.write("\n".join(lines) + "\n")
os.chmod(temporary, 0o600)
os.replace(temporary, path)
print("Configured read-only type=5 view and dedicated monitoring role; runtime-log notifications disabled")
