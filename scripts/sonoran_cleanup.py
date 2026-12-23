#!/usr/bin/env python3
"""Sonoran DB cleanup, on OUR side (Sonoran itself is unmodified). PREFLIGHT P6 option c.

Sonoran's own retention is at its minimum (RETENTION_DAYS_*=1, set before the first migrate), but that
drops whole chunks on its own schedule, leaves the `node` table forever, and keeps the hourly
aggregates for packet retention + 14 days. This job enforces ONE rule on every table:

    nothing older than 24 h, and no node that was not heard in the last 24 h.

What it runs (print it with --print-sql), as the postgres superuser inside the TimescaleDB container:
  1. introspection: every table, materialized view and continuous aggregate in schema public;
  2. one transaction: rows of nodes not heard in 24 h are deleted from node-keyed tables that have no
     time column ("orphan"), then those `node` rows, then every row older than the cutoff in each
     time-keyed table ("age"), then tables that must stay empty because their feature is off ("clear");
  3. every continuous aggregate is refreshed up to the cutoff hour, which removes the buckets whose raw
     rows are gone (they can't be DELETEd directly; refresh can't run inside a transaction);
  4. a post-check counting what is still older than the cutoff, per table.

FAIL CLOSED. The stamp file (--stamp) is written ONLY when the SQL ran cleanly, the post-check found
nothing, and every table in the database is classified in MANIFEST below (and every MANIFEST table
exists). A Sonoran upgrade that adds a table therefore stops the stamp until someone classifies it.
efmesh-ingest forwards nothing to Sonoran unless the stamp is fresh (--sanitize-cleanup-stamp,
max age 2 h), so a broken cleanup turns the Sonoran feed off. Deleting old rows is always done even
when classification fails (deleting is the privacy-safe direction).

Exit: 0 ok (stamp written), 1 SQL error or rows left over, 2 unclassified/missing tables.
Prints counts and table names only (no data, no secrets).

    scripts/sonoran_cleanup.py [--container efmesh-timescaledb-1] [--stamp .run/stamps/sonoran-cleanup.ok]
                               [--hours 24] [--every SECONDS] [--print-sql]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]

# Every table Sonoran v2026.12.07 creates in schema public (models.py + migrations), classified.
#   ("age", col)    DELETE rows with col < cutoff (or NULL)
#   ("node",)       the node table: DELETE nodes with last_heard < cutoff (or NULL)
#   ("orphan", col) node-keyed, no time column: DELETE rows whose col is not a node heard in 24 h
#   ("clear",)      feature off in our config (gaps siting): must hold nothing, DELETE everything
#   ("static",)     operator settings, no mesh data
MANIFEST: dict[str, tuple] = {
    # raw mesh data (hypertables)
    "packet": ("age", "first_seen_at"),
    "packet_key": ("age", "first_seen_at"),
    "packet_seen": ("age", "seen_at"),
    "mesh_packet_metrics": ("age", "time"),
    "position_metrics": ("age", "time"),
    "device_metrics": ("age", "time"),
    "environment_metrics": ("age", "time"),
    "power_metrics": ("age", "time"),
    "air_quality_metrics": ("age", "time"),
    "pax_metrics": ("age", "time"),
    "local_stats": ("age", "time"),
    "neighbor_metrics": ("age", "time"),
    "traceroute": ("age", "seen_at"),
    "text_message": ("age", "seen_at"),
    # nodes
    "node": ("node",),
    "node_config": ("age", "updated_at"),
    # job outputs and read models
    "daily_snapshot": ("age", "created_at"),
    "broadcast_run": ("age", "built_at"),
    "broadcast_node": ("orphan", "node_num"),
    "channel_nodes_run": ("age", "built_at"),
    "channel_node": ("orphan", "node_num"),
    "link_evidence_run": ("age", "built_at"),
    "link_evidence_link": ("age", "last_seen"),
    "link_evidence_node": ("orphan", "node_num"),
    "coverage_calibration": ("age", "generated_at"),
    "coverage_calibration_node": ("orphan", "node_num"),
    "gaps_index": ("age", "generated_at"),
    "gaps_run": ("age", "generated_at"),
    "gaps_node": ("orphan", "node_num"),
    "gaps_signal": ("orphan", "node_num"),
    "gaps_trace_answer": ("orphan", "node_num"),
    "gaps_siting": ("age", "generated_at"),
    "gaps_siting_area": ("clear",),
    "gaps_siting_point": ("clear",),
    "gaps_siting_candidate": ("clear",),
    # community contributions (contrib service; not used by EF, cleaned anyway)
    "contrib_heard": ("age", "last_heard"),
    "contrib_job": ("age", "issued"),
    "contrib_source": ("age", "received_at"),
    # RF (SDR) tables: no mesh node data, rf-ingest not run; cleaned by age anyway
    "rf_custom": ("age", "received_at"),
    "rf_heard": ("age", "bucket"),
    "rf_latest": ("age", "received_at"),
    "rf_spectrum": ("age", "received_at"),
    "rf_spectrum_hour": ("age", "t"),
    "rf_track": ("age", "received_at"),
    "rf_source": ("age", "last_seen"),
    "rf_station": ("age", "last_seen"),
    "rf_operator_log": ("age", "at"),
    "rf_hidden_mod": ("static",),
    "rf_trust": ("static",),
    "alembic_version": ("static",),
}
# Continuous aggregates (introspected, each needs a `bucket` column): refreshed, then checked.
# v2026.12.07 has these four (migrations i366, i368, i371); --print-sql shows them.
CAGG_TIME_COL = "bucket"
KNOWN_CAGGS = ["packet_hourly", "packet_seen_hourly", "packet_family_hourly", "packet_sender_port_hourly"]


class SqlError(RuntimeError):
    pass


def docker_psql(container: str):
    """Runner: SQL on stdin to psql inside the TimescaleDB container (local socket, postgres role).
    Returns stdout rows split on tabs. Raises SqlError on any psql error (ON_ERROR_STOP)."""
    def run(sql: str) -> list[list[str]]:
        r = subprocess.run(["docker", "exec", "-i", container, "psql", "-X", "-q", "-U", "postgres", "-d", "azmsh",
                            "-v", "ON_ERROR_STOP=1", "-AtF", "\t"], input=sql, capture_output=True, text=True)
        if r.returncode != 0:
            raise SqlError((r.stderr or r.stdout).strip().splitlines()[-1:] or ["psql failed"])
        return [line.split("\t") for line in r.stdout.splitlines() if line]
    return run


def q(name: str) -> str:
    if not name.replace("_", "").isalnum():
        raise ValueError(f"unexpected identifier {name!r}")
    return '"' + name + '"'


INTROSPECT = """SELECT c.relname, CASE WHEN ca.view_name IS NOT NULL THEN 'cagg' ELSE c.relkind::text END
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN timescaledb_information.continuous_aggregates ca
  ON ca.view_schema = 'public' AND ca.view_name = c.relname
WHERE n.nspname = 'public' AND (c.relkind IN ('r', 'p', 'm') OR ca.view_name IS NOT NULL)
ORDER BY 1;"""


def cleanup_sql(tables: set[str], cutoff: str) -> str:
    """The transaction. Each statement prints `<table>\\tdeleted\\t<n>`. Only tables that exist."""
    ts = f"'{cutoff}'::timestamptz"
    keep = f"(SELECT node_num FROM node WHERE last_heard >= {ts})"
    out = ["BEGIN;"]

    def delete(t: str, where: str) -> None:
        out.append(f"WITH d AS (DELETE FROM {q(t)} WHERE {where} RETURNING 1) "
                   f"SELECT '{t}', 'deleted', count(*) FROM d;")
    # 1. node-keyed tables without time first (gaps_node has a plain FK to node)
    for t, spec in MANIFEST.items():
        if t in tables and spec[0] == "orphan":
            delete(t, f"{q(spec[1])} IS NULL OR {q(spec[1])} NOT IN {keep}")
    # 2. nodes not heard in 24 h
    if "node" in tables:
        delete("node", f"last_heard IS NULL OR last_heard < {ts}")
    # 3. everything older than the cutoff
    for t, spec in MANIFEST.items():
        if t in tables and spec[0] == "age":
            delete(t, f"{q(spec[1])} IS NULL OR {q(spec[1])} < {ts}")
    for t, spec in MANIFEST.items():
        if t in tables and spec[0] == "clear":
            delete(t, "true")
    out.append("COMMIT;")
    return "\n".join(out) + "\n"


def refresh_sql(caggs: list[str], cutoff: str) -> str:
    """Outside any transaction. Two passes, so an aggregate built on another one sees it refreshed."""
    end = f"date_trunc('hour', '{cutoff}'::timestamptz)"
    calls = [f"CALL refresh_continuous_aggregate('{c}', NULL, {end});" for c in caggs]
    return "\n".join(calls + calls) + ("\n" if calls else "")


def check_sql(tables: set[str], caggs: list[str], cutoff: str) -> str:
    """Rows still older than the cutoff (or nodes not heard in 24 h), per table: `<table>\\tleft\\t<n>`."""
    ts = f"'{cutoff}'::timestamptz"
    keep = f"(SELECT node_num FROM node WHERE last_heard >= {ts})"
    parts = []
    for t, spec in MANIFEST.items():
        if t not in tables:
            continue
        if spec[0] == "age":
            w = f"{q(spec[1])} IS NULL OR {q(spec[1])} < {ts}"
        elif spec[0] == "node":
            w = f"last_heard IS NULL OR last_heard < {ts}"
        elif spec[0] == "orphan":
            w = f"{q(spec[1])} IS NULL OR {q(spec[1])} NOT IN {keep}"
        elif spec[0] == "clear":
            w = "true"
        else:
            continue
        parts.append(f"SELECT '{t}', 'left', count(*) FROM {q(t)} WHERE {w}")
    for c in caggs:
        # a bucket is old when it ENDS before the cutoff (the straddling hour still has fresh rows)
        parts.append(f"SELECT '{c}', 'left', count(*) FROM {q(c)} "
                     f"WHERE {CAGG_TIME_COL} < date_trunc('hour', {ts})")
    return "\n UNION ALL ".join(parts) + ";\n"


def write_stamp(path: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(datetime.now(UTC).isoformat() + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(p)          # new mtime = proof of a clean run


def run_once(runner, stamp: str | None, hours: float = 24.0, now: datetime | None = None,
             log=print) -> int:
    now = now or datetime.now(UTC)
    cutoff = (now - timedelta(hours=hours)).isoformat()
    try:
        rows = runner(INTROSPECT)
    except SqlError as e:
        log(f"ALERT sonoran-cleanup: introspection failed: {e}")
        return 1
    kinds = {r[0]: r[1] for r in rows}
    tables = {t for t, k in kinds.items() if k != "cagg"}
    caggs = sorted(t for t, k in kinds.items() if k == "cagg")
    unknown = sorted(tables - set(MANIFEST))
    missing = sorted(set(MANIFEST) - tables)
    rc = 0
    try:
        deleted = runner(cleanup_sql(tables, cutoff))
        if caggs:
            runner(refresh_sql(caggs, cutoff))
        left = runner(check_sql(tables, caggs, cutoff))
    except SqlError as e:
        log(f"ALERT sonoran-cleanup: SQL failed, stamp NOT written: {e}")
        return 1
    n_del = {r[0]: int(r[2]) for r in deleted if len(r) == 3 and r[1] == "deleted"}
    n_left = {r[0]: int(r[2]) for r in left if len(r) == 3 and r[1] == "left"}
    log(f"sonoran-cleanup: cutoff {cutoff}; deleted {sum(n_del.values())} rows "
        f"({', '.join(f'{t} {n}' for t, n in n_del.items() if n) or 'none'}); "
        f"{len(caggs)} aggregates refreshed")
    residual = {t: n for t, n in n_left.items() if n}
    expected = {t for t, s in MANIFEST.items() if t in tables and s[0] != "static"} | set(caggs)
    unchecked = sorted(expected - set(n_left))
    if residual or unchecked:
        log(f"ALERT sonoran-cleanup: rows older than {hours:g} h remain {residual} / unchecked {unchecked}; "
            "stamp NOT written")
        rc = 1
    if unknown or missing:
        log(f"ALERT sonoran-cleanup: schema drift, unclassified tables {unknown}, missing tables {missing}; "
            "old rows were still deleted, stamp NOT written (classify them in MANIFEST)")
        rc = 2
    if rc == 0 and stamp:
        write_stamp(stamp)
        log(f"sonoran-cleanup: ok, stamp {stamp}")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--container", default="efmesh-timescaledb-1")
    ap.add_argument("--stamp", default=str(STACK / ".run" / "stamps" / "sonoran-cleanup.ok"))
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--every", type=float, default=0, help="loop: run every N seconds (local native stack)")
    ap.add_argument("--print-sql", action="store_true", help="print the SQL for all MANIFEST tables and exit")
    a = ap.parse_args(argv)
    if a.hours <= 0 or a.hours > 24:
        ap.error("--hours must be in (0, 24]: the promise is 24 h at most")
    if a.print_sql:
        cut = "<now - 24 h>"
        print(INTROSPECT)
        print(cleanup_sql(set(MANIFEST), cut).replace(f"'{cut}'::timestamptz", "$cutoff"))
        print(refresh_sql(KNOWN_CAGGS, cut).replace(f"'{cut}'::timestamptz", "$cutoff"))
        print(check_sql(set(MANIFEST), KNOWN_CAGGS, cut).replace(f"'{cut}'::timestamptz", "$cutoff"))
        return 0
    runner = docker_psql(a.container)
    while True:
        rc = run_once(runner, a.stamp, a.hours)
        sys.stdout.flush()
        if not a.every:
            return rc
        time.sleep(a.every)


if __name__ == "__main__":
    sys.exit(main())
