#!/usr/bin/env python3
"""Run one native Sonoran process with ONLY the credentials its role needs (mirrors upstream compose's
x-no-credentials blanking), then exec it. Secrets go from .run/sonoran.native.env into the child's
environment, never into argv or logs.

    scripts/sonoran_env.py migrate|ingest|web|jobs -- <command> [args...]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
CREDS = ["DATABASE_URL", "DATABASE_URL_API", "DATABASE_URL_JOBS", "DATABASE_URL_MIGRATE", "POSTGRES_PASSWORD",
         "AZMSH_INGEST_PASSWORD", "AZMSH_API_PASSWORD", "AZMSH_JOBS_PASSWORD", "CHANNEL_KEYS", "MQTT_PASSWORD",
         "RF_MQTT_PASSWORD", "CONTRIB_MQTT_PASSWORD"]
KEEP = {
    "migrate": {"DATABASE_URL_MIGRATE", "AZMSH_INGEST_PASSWORD", "AZMSH_API_PASSWORD", "AZMSH_JOBS_PASSWORD"},
    "ingest": {"DATABASE_URL", "CHANNEL_KEYS", "MQTT_PASSWORD"},
    "web": {"DATABASE_URL_API"},
    "jobs": {"DATABASE_URL_JOBS"},
}


def load(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v
    return env


def main() -> int:
    role, sep, cmd = sys.argv[1], sys.argv[2], sys.argv[3:]
    if role not in KEEP or sep != "--" or not cmd:
        print(__doc__, file=sys.stderr)
        return 2
    env = load(STACK / ".run" / "sonoran.native.env")
    env["DATABASE_URL_MIGRATE"] = (f"postgresql+psycopg://postgres:{env['POSTGRES_PASSWORD']}"
                                   "@127.0.0.1:15432/azmsh")
    for k in CREDS:
        if k not in KEEP[role]:
            env[k] = ""
    # Native web: loopback, its own port. Ingest: trust the stack's local test CA for the broker's TLS
    # (Sonoran uses ssl.create_default_context(); OpenSSL reads SSL_CERT_FILE). Production uses a real
    # ACME certificate and needs neither.
    env["WEB_HOST"] = "127.0.0.1"
    env["WEB_PORT"] = env.get("WEB_BIND_PORT", "18000")
    # Native macOS only: the jobs supervisor measures memory through /proc (Linux), so run jobs in-process.
    # In the container (production) isolation stays on.
    env["JOBS_ISOLATE"] = "false"
    env["SSL_CERT_FILE"] = str(STACK / ".run" / "certs" / "ca.crt")
    child = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "USER")}
    child.update(env)
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    os.execvpe(cmd[0], cmd, child)
    return 1


if __name__ == "__main__":
    sys.exit(main())
