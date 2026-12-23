#!/usr/bin/env python3
"""Verify the local stack after `make seed`. Every check prints PASS/FAIL (or GAP for a privacy gap that is
known, measured and reported, not a stack fault). Exit 1 on any FAIL.

  1. ingest counts the seeded traffic (stats, its DB, the internal status endpoint)
  2. Sonoran still shows the nodes on its map, from the sanitized feed only (API + DB)
  3. Sonoran's login reads only msh/EFS, which only ingest can write (live ACL test, positive controls)
  4. the busy file stays internal (path/mode, site on 443, Sonoran, containers, status endpoint)
  5. Sonoran's DB holds no real node id, no name, no text or ciphertext, nothing finer than 19 bits,
     no opted-out node, no telemetry/neighbour/traceroute (P6 option c)
  6. the DB cleanup: nothing older than 24 h afterwards; fails closed on an unclassified table; a stale
     cleanup stamp turns the Sonoran feed off
  7. the organiser heat export: heat.json 0640 in its own 0750 directory; the organiser container (read-only,
     non-root) reads it and serves only heat.html + /data/heat.json, and sees no busy.json, stats.json or DB;
     nothing heat-related is reachable from the public site (efmesh-deploy docs/ORGANISER.md)
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
RUN = STACK / ".run"
INGEST_DIR = Path(os.environ.get("EFMESH_INGEST_DIR", STACK.parent / "efmesh-ingest"))
sys.path.insert(0, str(INGEST_DIR))
import paho.mqtt.client as mqtt  # noqa: E402

from efmesh_ingest.run import check_busy_path  # noqa: E402
from tests import synth  # noqa: E402

CA = str(RUN / "certs" / "ca.crt")
SONORAN = "http://127.0.0.1:18000"
STATUS = "http://127.0.0.1:18787"
TSDB = "efmesh-timescaledb-1"
ORG = "efmesh-organiser-1"
HEAT_MARKERS = (b'"kind":"efmesh-heat"', b'"kind": "efmesh-heat"', b'name="efmesh-scope" content="organiser-only"')
ALLOWED = {f"msh/{r}/2/e/{c}/" for r in ("EF", "EFT") for c in ("MediumFast", "forest-chat", "Weather")}
fails: list[str] = []
gaps: list[str] = []


def check(ok: bool, msg: str) -> None:
    print(("PASS " if ok else "FAIL ") + msg)
    if not ok:
        fails.append(msg)


def gap(cond: bool, msg: str) -> None:
    """A privacy gap: printed as GAP when present (expected today), PASS if it ever closes."""
    print(("GAP  " if cond else "PASS ") + msg)
    if cond:
        gaps.append(msg)


def secret(name: str) -> str:
    return (RUN / "secrets" / name).read_text().strip()


def get(url: str, token: str | None = None, ctx=None, host: str | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def sql(q: str) -> list[list[str]]:
    out = subprocess.run(["docker", "exec", TSDB, "psql", "-U", "postgres", "-d", "azmsh", "-AtF", "\t", "-c", q],
                         check=True, capture_output=True, text=True).stdout
    return [line.split("\t") for line in out.splitlines() if line]


def num(node_id: str) -> int:
    return int(node_id[1:], 16)


# ---------------------------------------------------------------- 1. ingest
def ingest(plan: dict) -> None:
    print("\n== 1. efmesh-ingest counts the traffic")
    base = plan.get("ingest_baseline", {})
    # + one control packet per earlier verify run (section 3 publishes one allowed packet with a fresh id)
    exp_new = plan["unique_packets"] - len(plan["optout_nodes"]) + plan.get("verify_controls", 0)
    exp_opt = sum(1 for _ in plan["optout_nodes"]) * 2          # each opted-out packet: 1 camp + 1 public copy
    deadline = time.time() + 60                                  # ingest writes stats every --interval (10 s)
    while True:
        cur = json.loads((RUN / "internal" / "stats.json").read_text())
        st = {k: cur.get(k, 0) - base.get(k, 0) for k in set(cur) | set(base)}
        if st.get("new", 0) >= exp_new or time.time() > deadline:
            break
        time.sleep(2)
    check(st.get("new") == exp_new, f"ingest stored {st.get('new')} unique packets from this seed (expected {exp_new})")
    exp_dup = plan["sent_total"] - plan["unique_packets"] - exp_opt + len(plan["optout_nodes"])
    check(st.get("dup") == exp_dup, f"ingest deduped {st.get('dup')} gateway copies (expected {exp_dup}; "
          "every node is a gateway)")
    check(st.get("drop:not_ok_to_mqtt") == exp_opt,
          f"ingest dropped {st.get('drop:not_ok_to_mqtt')} opted-out envelopes (OK-to-MQTT bit off)")
    others = {k: v for k, v in st.items() if k.startswith("drop:") and k != "drop:not_ok_to_mqtt" and v}
    check(not others, f"no other ingest drops (rate cap, decrypt, root): {others}")
    db = sqlite3.connect(f"file:{RUN / 'ingest' / 'efmesh.db'}?mode=ro", uri=True)
    n_nodes = db.execute("SELECT count(*) FROM nodes").fetchone()[0]
    max_bits = db.execute("SELECT max(cell_bits) FROM nodes").fetchone()[0]
    check(n_nodes >= len(plan["public_nodes"]) + 1, f"ingest has {n_nodes} node rows (pseudonymous; this seed: "
          f"{len(plan['public_nodes'])} public + 1 exact-position node; opted-out none)")
    check(max_bits is not None and max_bits <= 19, f"ingest's finest stored cell is {max_bits} bits (cap 19; "
          "the 32-bit node was re-coarsened)")
    tok = secret("status.token")
    # The busy JSON is rewritten every --interval (10 s): use a snapshot made after the counts were complete.
    from datetime import datetime
    t_ready, levels = time.time(), {}
    while time.time() < t_ready + 40:
        code, body = get(STATUS + "/busy", tok)
        if code == 200:
            b = json.loads(body)
            if datetime.fromisoformat(b["generated_at"]).timestamp() > t_ready:
                levels = {s["stage"]: s["level"] for s in b["stages"]}
                break
        time.sleep(2)
    check(levels == {"Stage A (fake)": "Busy", "Stage B (fake)": "Normal", "Stage C (fake)": "Quiet"},
          f"busy levels via the internal status endpoint: {levels} (70/20/3 seeded; C under k=5)")
    code, body = get(f"{STATUS}/node/{num(plan['public_nodes'][0])}/status", tok)
    check(code == 200 and "heardAgoMin" in json.loads(body), f"bot 'check' for a seeded node: {code} {body!r}")
    code, body = get(f"{STATUS}/node/{num(plan['optout_nodes'][0])}/status", tok)
    check(code == 200 and json.loads(body) is None, f"bot 'check' for an opted-out node: never heard ({body!r})")


# ---------------------------------------------------------------- 2. Sonoran shows nodes + positions
def on_grid(table: str, lat: str, lon: str, bits: str) -> str:
    """SQL: rows whose stored coordinate is NOT the cell centre of the grid its own precision implies."""
    return (f"SELECT count(*) FROM {table} WHERE {lat} IS NOT NULL AND ({bits} IS NULL OR {bits} > 19 OR "
            f"mod(round({lat}*1e7)::bigint + 2147483648, (2^(32-{bits}))::bigint) <> (2^(31-{bits}))::bigint OR "
            f"mod(round({lon}*1e7)::bigint + 2147483648, (2^(32-{bits}))::bigint) <> (2^(31-{bits}))::bigint)")


def sonoran_nodes(plan: dict) -> None:
    print("\n== 2. Sonoran still shows the mesh on its map (sanitized feed only)")
    # + the stock node with an exact position (capped to 19 bits) + verify's own control nodes (earlier runs)
    want = len(plan["public_nodes"]) + 1 + len(plan.get("control_nodes", []))
    deadline = time.time() + 120                  # Sonoran's ingest drains at ~50 envelopes/s
    while True:
        code, body = get(SONORAN + "/api/map/nodes")
        m = json.loads(body) if code == 200 else {}
        feats = m if isinstance(m, list) else m.get("nodes", [])
        if len(feats) >= want or time.time() > deadline:
            break
        time.sleep(3)
    check(len(feats) == want, f"/api/map/nodes places {len(feats)} nodes (expected {want}: {len(plan['public_nodes'])} "
          f"opted-in public nodes + the exact-position node + {len(plan.get('control_nodes', []))} verify controls; "
          "0 opted-out)")
    bits = {f.get("precision_bits") for f in feats}
    check(bits == {19}, f"the map API reports precision_bits {bits} for every node (19 bits = ~90 x 65 m cell)")
    ids = [f.get("node_id", "") for f in feats]
    check(all(len(i) == 9 and i[0] == "!" and int(i[1:], 16) for i in ids),
          "every map node has a normal-looking !xxxxxxxx id (daily pseudonym)")
    names = {f.get("long_name") for f in feats}
    check(all(f.get("long_name") in (None, f.get("node_id", "")[-4:]) for f in feats),
          f"map names are the pseudonym's short form or empty ({len(names)} distinct)")
    code, body = get(SONORAN + "/api/nodes?limit=500")
    nodes = json.loads(body) if code == 200 else []
    gws = {n.get("node_id") for n in nodes if n.get("is_mqtt_gateway")}
    allowed_gws = set(plan["camp_gateways"]) | {"!00707562"}
    check(gws and gws <= allowed_gws, f"gateways in Sonoran: {sorted(gws)} (camp gateways keep their id; every "
          "public gateway is the one label !00707562 = 'pub')")
    rows = sql(on_grid("node", "last_lat", "last_lon", "last_position_precision_bits"))
    check(rows == [["0"]], "every node position in Sonoran is a cell centre at <= 19 bits")


# ---------------------------------------------------------------- 3. no squad / PKI
class Sub:
    def __init__(self, user: str, topic: str) -> None:
        self.got: list[str] = []
        self.ready = threading.Event()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"verify-{user}", protocol=mqtt.MQTTv5)
        c.tls_set_context(ssl.create_default_context(cafile=CA))
        c.username_pw_set(user, secret(f"{user}.pw"))
        c.on_connect = lambda cl, u, f, rc, p: cl.subscribe(topic, qos=1)
        c.on_subscribe = lambda cl, u, mid, rcs, p: self.ready.set()
        c.on_message = lambda cl, u, msg: self.got.append(msg.topic)
        c.connect("127.0.0.1", 18883, 30)
        c.loop_start()
        if not self.ready.wait(15):
            raise SystemExit(f"FAIL {user} could not subscribe")
        self.c = c

    def close(self) -> None:
        self.c.disconnect()
        self.c.loop_stop()


def pub_rc(user: str, port: int, topic: str, payload: bytes) -> int | None:
    """PUBACK reason code for one QoS-1 publish as `user` (135 = not authorized)."""
    w = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"verify-{user}-w-{int(time.time()*1000)%100000}",
                    protocol=mqtt.MQTTv5)
    w.tls_set_context(ssl.create_default_context(cafile=CA))
    w.username_pw_set(user, secret(f"{user}.pw"))
    rc = {}
    w.on_publish = lambda cl, u, mid, r, p: rc.setdefault("rc", r.value)
    w.connect("127.0.0.1", port, 30)
    w.loop_start()
    w.publish(topic, payload, qos=1).wait_for_publish(10)
    time.sleep(0.5)
    w.disconnect()
    w.loop_stop()
    return rc.get("rc")


def no_squad_pki(plan: dict) -> None:
    print("\n== 3. Sonoran reads only msh/EFS, and only ingest writes it")
    check(plan["efgw_forbidden_rcs"] == [135] * 4 and plan["camp_forbidden_rcs"] == [135],
          f"seed: gateway logins refused on PKI/squad/other root/map: {plan['efgw_forbidden_rcs']}, "
          f"camp PKI: {plan['camp_forbidden_rcs']}")
    obs, son = Sub("observer", "msh/#"), Sub("sonoran", "msh/#")   # sonoran asks for EVERYTHING
    time.sleep(1)
    # Raw traffic Sonoran must never get: the forbidden topics (rogue = test login) and a normal public
    # position on msh/EF. The position is a control: ingest accepts it and must republish it on msh/EFS.
    node = 0x0E5FFFFF
    pid = 400_000_000 + int(time.time()) % 100_000_000
    pkt = synth.encrypted_packet("MediumFast", node, pid, synth.data_position(43.7031, -86.3671, bits=19))
    plan["verify_controls"] = plan.get("verify_controls", 0) + 1
    plan["control_nodes"] = sorted(set(plan.get("control_nodes", [])) | {f"!{node:08x}"})
    (RUN / "seed-plan.json").write_text(json.dumps(plan, indent=1))
    payload = synth.envelope("MediumFast", "!e5000001", pkt)[1]
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="verify-rogue", protocol=mqtt.MQTTv5)
    c.tls_set_context(ssl.create_default_context(cafile=CA))
    c.username_pw_set("rogue", secret("rogue.pw"))
    c.connect("127.0.0.1", 18883, 30)
    c.loop_start()
    for t in plan["forbidden_topics"]:
        c.publish(t, payload, qos=1).wait_for_publish(10)
    c.disconnect()
    c.loop_stop()
    rc_ok = pub_rc("efgw", 18883, "msh/EF/2/e/MediumFast/!e5000001", payload)
    time.sleep(3)
    efs = "msh/EFS/2/e/"
    rc_efgw = pub_rc("efgw", 18883, efs + "MediumFast/!00707562", payload)
    rc_camp = pub_rc("camp-sherwood", 18884, efs + "MediumFast/!ca5e0001", payload)
    rc_son = pub_rc("sonoran", 18883, efs + "MediumFast/!00707562", payload)
    obs.close()
    son.close()
    check(rc_ok == 0, f"control: efgw may publish a public position on msh/EF (PUBACK {rc_ok})")
    check(set(plan["forbidden_topics"]) <= set(obs.got) and "msh/EF/2/e/MediumFast/!e5000001" in obs.got,
          f"positive control: the test observer received all {len(plan['forbidden_topics'])} forbidden topics "
          "and the raw control")
    raw = [t for t in son.got if not t.startswith(efs)]
    check(not raw, f"sonoran login subscribed to msh/# got no raw topic (non-EFS: {sorted(set(raw))})")
    check(efs + "MediumFast/!00707562" in son.got,
          f"sonoran login got the control as ingest's sanitized copy on {efs}MediumFast/!00707562 "
          f"({len(son.got)} EFS messages)")
    check((rc_efgw, rc_camp, rc_son) == (135, 135, 135),
          f"nobody but ingest may write msh/EFS: efgw {rc_efgw}, camp {rc_camp}, sonoran {rc_son} (135 = refused)")
    rows = sql("SELECT mqtt_topic FROM packet_seen GROUP BY 1")
    bad = [r[0] for r in rows if not r[0].startswith(efs)]
    check(rows and not bad, f"Sonoran DB: {len(rows)} distinct upload topics, all msh/EFS (raw: {bad})")
    rows = sql("SELECT channel, count(*) FROM packet GROUP BY 1 ORDER BY 1")
    check(all(r[0] in ("MediumFast", "forest-chat", "Weather") for r in rows),
          f"Sonoran DB packets by channel: {rows} (no PKI, no squad)")


# ---------------------------------------------------------------- 4. busy file internal
def busy_internal() -> None:
    print("\n== 4. The busy file stays internal")
    p = RUN / "internal" / "busy.json"
    st, dst = p.stat(), p.parent.stat()
    check(oct(st.st_mode & 0o777) == "0o640" and oct(dst.st_mode & 0o777) == "0o750",
          f"busy.json mode {oct(st.st_mode & 0o777)} in a {oct(dst.st_mode & 0o777)} directory (not world-readable)")
    try:
        check_busy_path(str(p))
        check(True, "busy.json path passes efmesh-ingest's web-root refusal")
    except ValueError as e:
        check(False, f"busy path refused: {e}")
    ctx = ssl.create_default_context(cafile=CA)
    leaked = []
    for path in ("/busy.json", "/internal/busy.json", "/.run/internal/busy.json", "/stats.json"):
        code, body = get("https://127.0.0.1:10443" + path, ctx=ctx, host="efmesh.local")
        if b"generated_at" in body or b"Stage A" in body or b"dup" in body:
            leaked.append(path)
    code, body = get("https://127.0.0.1:10443/", ctx=ctx, host="efmesh.local")
    check(code == 200 and not leaked, f"public site through the 443 router (cert verified) answers, and serves "
          f"no busy/stats data on 4 likely paths (leaks: {leaked})")
    for path in ("/busy.json", "/internal/busy.json", "/api/busy"):
        code, body = get(SONORAN + path)
        if b"generated_at" in body:
            leaked.append("sonoran" + path)
    check(not leaked, "Sonoran serves no busy data")
    found = []
    for ct in ("efmesh-site-1", "efmesh-router-1", "efmesh-broker-1", TSDB):
        r = subprocess.run(["docker", "exec", ct, "sh", "-c",
                            "find / -xdev -name 'busy*.json' 2>/dev/null | head -3"], capture_output=True, text=True)
        if r.stdout.strip():
            found.append(f"{ct}: {r.stdout.strip()}")
    check(not found, f"no container can see a busy file (site, router, broker, database): {found}")
    code, _ = get(STATUS + "/busy")
    code2, _ = get(STATUS + "/busy", "x" * 32)
    check(code == 401 and code2 == 401, f"status endpoint without / with a wrong token: {code}/{code2}")
    lst = subprocess.run(["lsof", "-nP", "-iTCP:18787", "-sTCP:LISTEN"], capture_output=True, text=True).stdout
    check("127.0.0.1:18787" in lst and "*:18787" not in lst, "status endpoint listens on 127.0.0.1 only")
    s = socket.socket()
    s.settimeout(2)
    lan = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True).stdout.strip()
    if lan:
        refused = s.connect_ex((lan, 18787)) != 0
        check(refused, f"status endpoint is not reachable on the LAN address")
    s.close()


# ---------------------------------------------------------------- 5. Sonoran privacy (P6 option c)
NODE_COLS = {"node": ["node_num"], "packet": ["from_node_num", "to_node_num"],
             "packet_seen": ["from_node_num", "gateway_node_num"], "position_metrics": ["node_num"],
             "mesh_packet_metrics": ["from_node_num", "to_node_num", "reporting_gateway_node_num",
                                     "relay_node_num", "next_hop_node_num"]}


def sonoran_privacy(plan: dict) -> None:
    print("\n== 5. Sonoran's DB: what the sanitized feed lets through (P6 option c)")
    from meshtastic.protobuf import mesh_pb2
    real = {num(i) for i in plan["real_ids"]}
    seen: set[int] = set()
    for t, cols in NODE_COLS.items():
        for c in cols:
            seen |= {int(r[0]) for r in sql(f"SELECT DISTINCT {c} FROM {t} WHERE {c} IS NOT NULL")}
    hit = sorted(f"!{n:08x}" for n in seen & real)
    check(not hit, f"no real node or public gateway id from the synthetic data ({len(real)} ids) in any id column "
                   f"of Sonoran's DB ({len(seen)} distinct ids stored): {hit}")
    texts = "\n".join(r[0] for r in sql("SELECT coalesce(node_id,'') || ' ' || coalesce(last_mqtt_topic,'') FROM node") +
                      sql("SELECT mqtt_topic FROM packet_seen GROUP BY 1") +
                      sql("SELECT coalesce(payload_json::text,'') FROM packet"))
    hit = [i for i in plan["real_ids"] if i[1:] in texts]
    check(not hit, f"no real id as text in node ids, topics or stored payloads: {hit}")
    raws = [bytes.fromhex(r[0]) for r in sql("SELECT encode(raw_bytes, 'hex') FROM packet WHERE raw_bytes IS NOT NULL")]
    hit = [f"!{n:08x}" for n in real if any(n.to_bytes(4, "little") in b for b in raws)]
    check(not hit, f"no real id inside the {len(raws)} stored raw packets: {hit}")

    n = sql("SELECT count(*) FROM node WHERE long_name LIKE 'EF node%' OR short_name LIKE 'EF node%'")[0][0]
    m = sql("SELECT count(*) FROM node WHERE (long_name IS NOT NULL AND long_name <> right(node_id, 4)) "
            "OR (short_name IS NOT NULL AND short_name <> right(node_id, 4))")[0][0]
    pj = sql(f"SELECT count(*) FROM packet WHERE payload_json::text LIKE '%{plan['name_prefix']}%'")[0][0]
    hw = sql("SELECT count(*) FROM node WHERE hw_model IS NOT NULL OR public_key IS NOT NULL")[0][0]
    check(n == m == pj == hw == "0", f"no names: real names {n}, names other than the pseudonym short form {m}, "
                                    f"names in payloads {pj}, hardware model / public key {hw}")
    named = sql("SELECT count(*) FROM node WHERE long_name IS NOT NULL")[0][0]
    print(f"INFO {named} nodes carry a NodeInfo name, all = the last 4 hex digits of their daily pseudonym")

    t = sql("SELECT count(*) FROM packet WHERE portnum IN (1, 7)")[0][0]
    tm = sql("SELECT count(*) FROM text_message")[0][0]
    op = sql("SELECT count(*) FROM packet WHERE payload_state IS DISTINCT FROM 'readable'")[0][0]
    enc = 0
    for b in raws:
        p = mesh_pb2.MeshPacket()
        p.ParseFromString(b)
        enc += p.WhichOneof("payload_variant") != "decoded"
    check(t == tm == op == "0" and enc == 0 and raws,
          f"no text or ciphertext: text packets {t}, text bodies {tm}, unreadable (opaque/PKI) packets {op}, "
          f"stored raw packets that are encrypted {enc}/{len(raws)}")
    ports = sorted(int(r[0]) for r in sql("SELECT DISTINCT portnum FROM packet"))
    other = {tb: sql(f"SELECT count(*) FROM {tb}")[0][0] for tb in
             ("device_metrics", "environment_metrics", "power_metrics", "neighbor_metrics", "traceroute",
              "local_stats", "air_quality_metrics", "pax_metrics")}
    check(set(ports) <= {3, 4} and all(v == "0" for v in other.values()),
          f"only POSITION (3) and NODEINFO (4) stored: ports {ports}; telemetry/neighbour/traceroute rows {other}")

    fine = sql(on_grid("position_metrics", "latitude", "longitude", "precision_bits"))[0][0]
    fine2 = sql(on_grid("node", "last_lat", "last_lon", "last_position_precision_bits"))[0][0]
    mx = sql("SELECT max(precision_bits), count(*) FROM position_metrics")[0]
    check(fine == fine2 == "0", f"no position finer than 19 bits: {mx[1]} positions, max precision {mx[0]}; "
                                f"off-grid or > 19 bits: position_metrics {fine}, node {fine2} "
                                "(the 32-bit stock node arrives at 19)")
    placed = int(sql("SELECT count(*) FROM node WHERE last_lat IS NOT NULL")[0][0])
    want = len(plan["public_nodes"]) + 1 + len(plan.get("control_nodes", []))
    st = json.loads((RUN / "internal" / "stats.json").read_text())
    check(placed == want and st.get("sanitize:forwarded", 0) > 0,
          f"no opted-out node: Sonoran has {placed} positioned nodes = the {want} opted-in ones (the "
          f"{len(plan['optout_nodes'])} opted-out nodes sent only positions; ingest dropped them, "
          f"sanitizer forwarded {st.get('sanitize:forwarded')})")
    env = (RUN / "sonoran.native.env").read_text()
    from efmesh_ingest import crypto
    from efmesh_ingest.config import DEFAULT_CHANNELS
    import base64
    keys = {base64.b64encode(crypto.expand_psk(v)).decode() for v in DEFAULT_CHANNELS.values()}
    line = next(l for l in env.splitlines() if l.startswith("CHANNEL_KEYS="))
    check(not (set(line.split("=", 1)[1].split(",")) & keys) and line.split("=", 1)[1].strip(),
          "Sonoran holds none of the published channel keys (CHANNEL_KEYS = one unused random key)")


# ---------------------------------------------------------------- 6. cleanup job
def cleanup_job(plan: dict) -> None:
    print("\n== 6. Sonoran DB cleanup (24 h, fail closed)")
    stamp = RUN / "stamps" / "sonoran-cleanup.ok"
    cl = [str(INGEST_DIR / ".venv" / "bin" / "python"), str(STACK / "scripts" / "sonoran_cleanup.py"),
          "--stamp", str(stamp)]
    # Aged rows: copies of real (sanitized) rows moved 25-30 h into the past, plus a node unheard for 25 h.
    for t, tc in (("position_metrics", "time"), ("packet_seen", "seen_at"), ("mesh_packet_metrics", "time")):
        cols = [r[0] for r in sql(f"SELECT column_name FROM information_schema.columns WHERE table_name = '{t}' "
                                  "AND table_schema = 'public' AND is_identity = 'NO' AND is_generated = 'NEVER' "
                                  "AND coalesce(column_default, '') NOT LIKE 'nextval%' ORDER BY ordinal_position")]
        sel = ", ".join(f"{c} - interval '26 hours'" if c == tc else c for c in cols)
        sql(f"INSERT INTO {t} ({', '.join(cols)}) SELECT {sel} FROM {t} LIMIT 5")
    sql("INSERT INTO node (node_num, node_id, first_seen, updated_at, last_heard, last_lat, last_lon, "
        "last_position_precision_bits) VALUES (2117271553, '!7e340001', now() - interval '30 hours', "
        "now() - interval '25 hours', now() - interval '25 hours', 43.7, -86.35, 19)")
    old = sql("SELECT (SELECT count(*) FROM position_metrics WHERE time < now() - interval '24 hours') + "
              "(SELECT count(*) FROM packet_seen WHERE seen_at < now() - interval '24 hours') + "
              "(SELECT count(*) FROM node WHERE last_heard < now() - interval '24 hours')")[0][0]
    live_before = int(sql("SELECT count(*) FROM node WHERE last_heard >= now() - interval '24 hours'")[0][0])
    m0 = stamp.stat().st_mtime if stamp.exists() else 0
    time.sleep(1.1)
    r = subprocess.run(cl, capture_output=True, text=True)
    print("INFO " + r.stdout.strip().replace("\n", "\nINFO "))
    check(r.returncode == 0 and stamp.stat().st_mtime > m0,
          f"cleanup exit {r.returncode} with {old} aged rows planted; stamp refreshed")
    # Independent of the job's own post-check: every hypertable's time column, node.last_heard, and every
    # continuous aggregate's bucket.
    hts = sql("SELECT hypertable_name, column_name FROM timescaledb_information.dimensions "
              "WHERE hypertable_schema = 'public' AND dimension_type = 'Time'")
    caggs = {r[0] for r in sql("SELECT view_name FROM timescaledb_information.continuous_aggregates")}
    mat = {r[0] for r in sql("SELECT materialization_hypertable_name FROM timescaledb_information.continuous_aggregates")}
    left = {}
    for h, c in hts:
        if h in mat:
            continue
        n = int(sql(f"SELECT count(*) FROM {h} WHERE {c} < now() - interval '24 hours'")[0][0])
        if n:
            left[h] = n
    for v in caggs:
        n = int(sql(f"SELECT count(*) FROM {v} WHERE bucket < date_trunc('hour', now() - interval '24 hours')")[0][0])
        if n:
            left[v] = n
    n = int(sql("SELECT count(*) FROM node WHERE last_heard IS NULL OR last_heard < now() - interval '24 hours'")[0][0])
    if n:
        left["node"] = n
    check(not left, f"nothing older than 24 h after cleanup ({len(hts)} hypertables, {len(caggs)} aggregates, "
                    f"node.last_heard): {left}")
    live_after = int(sql("SELECT count(*) FROM node")[0][0])
    check(live_after == live_before, f"cleanup kept every node heard in 24 h ({live_after}/{live_before})")

    # Fail closed 1: an unclassified table (a Sonoran upgrade) -> exit 2, stamp NOT refreshed.
    sql("CREATE TABLE IF NOT EXISTS zz_efmesh_unclassified (t timestamptz)")
    m1 = stamp.stat().st_mtime
    time.sleep(1.1)
    r = subprocess.run(cl, capture_output=True, text=True)
    sql("DROP TABLE zz_efmesh_unclassified")
    check(r.returncode == 2 and stamp.stat().st_mtime == m1 and "zz_efmesh_unclassified" in r.stdout,
          f"unclassified table: cleanup exit {r.returncode}, stamp untouched, table named in the ALERT")

    # Fail closed 2: a stale stamp turns the Sonoran feed off at the ingest; a clean run turns it back on.
    def control(pid: int) -> None:
        p = synth.encrypted_packet("forest-chat", 0x0E5FFFFE, pid, synth.data_position(43.7029, -86.3601, bits=19))
        pub_rc("efgw", 18883, "msh/EF/2/e/forest-chat/!e5000002", synth.envelope("forest-chat", "!e5000002", p)[1])

    def sstats() -> dict:
        time.sleep(3)    # ingest writes stats every --flush-seconds (1 s)
        return json.loads((RUN / "internal" / "stats.json").read_text())
    son = Sub("sonoran", "msh/#")
    stale = time.time() - 3 * 3600
    os.utime(stamp, (stale, stale))
    before = sstats()
    base = 410_000_000 + int(time.time()) % 50_000_000
    control(base)
    after = sstats()
    got_stale = list(son.got)
    r = subprocess.run(cl, capture_output=True, text=True)
    control(base + 1)
    after2 = sstats()
    son.close()
    d_stale = after.get("sanitize:drop:cleanup_stale", 0) - before.get("sanitize:drop:cleanup_stale", 0)
    check(d_stale == 1 and not got_stale,
          f"stale stamp (3 h): ingest forwarded nothing to Sonoran (cleanup_stale drops +{d_stale}, "
          f"EFS messages {len(got_stale)})")
    check(r.returncode == 0 and len(son.got) == 1 and after2.get("sanitize:forwarded", 0) > after.get("sanitize:forwarded", 0),
          f"after a clean cleanup run the feed resumes ({len(son.got)} EFS message)")
    plan["verify_controls"] = plan.get("verify_controls", 0) + 2
    plan["control_nodes"] = sorted(set(plan.get("control_nodes", [])) | {"!0e5ffffe"})
    (RUN / "seed-plan.json").write_text(json.dumps(plan, indent=1))


# ---------------------------------------------------------------- 7. organiser heat export
def dexec(ct: str, script: str) -> subprocess.CompletedProcess:
    """sh -c inside a container, as the container's own (non-root) user."""
    return subprocess.run(["docker", "exec", ct, "sh", "-c", script], capture_output=True, text=True)


def org_http(path: str) -> tuple[str, str]:
    """(status, body) from the organiser's nginx on 127.0.0.1:8090, asked from inside its container (it has no
    network locally; busybox wget prints the status line with -S)."""
    r = dexec(ORG, f"wget -S -q -O - 'http://127.0.0.1:8090{path}' 2>/tmp/h; cat /tmp/h >&2")
    st = next((ln.split()[1] for ln in r.stderr.splitlines() if ln.strip().startswith("HTTP/")), "none")
    return st, r.stdout


def organiser_heat() -> None:
    print("\n== 7. Organiser heat export (internal; org.efmesh.com behind Access)")
    d = RUN / "internal" / "organiser"
    p = d / "heat.json"
    log = RUN / "logs" / "efmesh-ingest.log"
    alerts = [ln for ln in log.read_text(errors="replace").splitlines() if "ALERT heat" in ln] if log.exists() else []
    check(not alerts, f"no heat ALERT in the ingest log: {alerts[-1:]}")
    # ingest writes heat.json when the first FULLY observed 15-min bucket closes: up to 30 min after start.
    pid = RUN / "pids" / "efmesh-ingest.pid"
    age = time.time() - pid.stat().st_mtime if pid.exists() else 1e9
    if not p.exists():
        check(age < 1800, f"heat.json exists (missing; ingest started {age / 60:.0f} min ago, first write is due "
                          "within 30 min of start: rerun verify after that)")
        print("SKIP the rest of section 7 needs heat.json")
        return
    st, dst = p.stat(), d.stat()
    check(oct(st.st_mode & 0o777) == "0o640" and oct(dst.st_mode & 0o777) == "0o750",
          f"heat.json mode {oct(st.st_mode & 0o777)} in a {oct(dst.st_mode & 0o777)} directory")
    raw = p.read_bytes()
    h = json.loads(raw)
    # No buckets yet is fine in the first 30 min (no fully observed bucket has closed); after that it is a failure.
    check(h.get("kind") == "efmesh-heat" and h.get("scope") == "organiser-only" and (h.get("buckets") or age < 1800),
          f"heat.json is the organiser export (kind {h.get('kind')!r}, scope {h.get('scope')!r}, "
          f"{len(h.get('buckets') or [])} buckets" + ("" if h.get("buckets") else
          f"; none yet, ingest started {age / 60:.0f} min ago: seed again after the next quarter hour and rerun") + ")")
    others = sorted(f for f in os.listdir(d) if f != "heat.json" and not f.startswith(".tmp-"))
    check(not others, f"the organiser export directory holds heat.json only (others: {others})")
    try:
        check_busy_path(str(p), flag="--heat-json")
        check(True, "heat.json path passes efmesh-ingest's web-root refusal")
    except ValueError as e:
        check(False, f"heat path refused: {e}")

    # The organiser container: what it is allowed, and what it can see.
    r = subprocess.run(["docker", "inspect", ORG], capture_output=True, text=True)
    if r.returncode != 0:
        check(False, f"organiser container {ORG} exists ({r.stderr.strip()[:120]})")
        return
    info = json.loads(r.stdout)[0]
    user, ro = info["Config"].get("User", ""), info["HostConfig"].get("ReadonlyRootfs")
    check(info["State"].get("Running") and ro and user and user.split(":")[0] not in ("0", "root"),
          f"organiser runs read-only ({ro}) as non-root user {user!r}")
    mounts = [(m.get("Name") or m.get("Source", ""), m["Destination"], m.get("RW")) for m in info["Mounts"]]
    exp = [m for m in mounts if m[1] == "/srv/organiser-export"]
    bad = [m for m in mounts if m[2] or "ingest" in m[0] or m[0].rstrip("/").endswith(("/.run", "/.run/internal"))]
    check(len(exp) == 1 and (exp[0][0].endswith("/.run/internal/organiser") or exp[0][0].endswith("organiser_export"))
          and not bad, f"organiser mounts are all read-only, the export is ONLY the organiser directory, no ingest "
                       f"data: {[(s.split('/')[-1] or s, dst) for s, dst, _ in mounts]} (bad: {bad})")
    r = dexec(ORG, "id -u; cat /srv/organiser-export/heat.json")
    uid, _, body = r.stdout.partition("\n")
    check(r.returncode == 0 and uid.strip() != "0" and body.encode().strip() == raw.strip(),
          f"organiser (uid {uid.strip()}) reads heat.json from its mount (exit {r.returncode}{r.stderr.strip()[:80]})")
    r = dexec(ORG, "find / \\( -path /proc -o -path /sys \\) -prune -o \\( -name 'busy*.json' -o -name 'stats*.json' "
                   "-o -name '*.db' -o -name '*.db-*' -o -name 'seed-plan.json' -o -name '*.pw' -o -name '*.token' "
                   "\\) -print 2>/dev/null; ls -A /srv/organiser-export")
    lines = r.stdout.split()
    check(lines == ["heat.json"] or (lines and all(x == "heat.json" or x.startswith(".tmp-") for x in lines)),
          f"organiser cannot see busy.json, stats.json, the DB or any secret (it sees: {lines})")
    r = dexec(ORG, "touch /srv/organiser-export/x 2>/dev/null && echo W1; touch /srv/organiser/x 2>/dev/null && "
                   "echo W2; touch /x 2>/dev/null && echo W3; echo done")
    check(r.stdout.split() == ["done"], f"organiser can write nothing (export, site, root fs): {r.stdout.split()}")
    code, body = org_http("/data/heat.json")
    check(code == "200" and json.loads(body or "{}").get("kind") == "efmesh-heat",
          f"organiser serves /data/heat.json ({code}, the live export)")
    code, body = org_http("/heat.html")
    check(code == "200" and 'content="organiser-only"' in body, f"organiser serves heat.html ({code})")
    served = {}
    for path in ("/data/busy.json", "/data/stats.json", "/data/meta.json", "/data/flow.json", "/data/stages.geojson",
                 "/data/heat.json/../busy.json", "/data/", "/busy.json", "/stats.json", "/.tmp-x", "/data/x.db"):
        code, _ = org_http(path)
        if code != "404":
            served[path] = code
    check(not served, f"every other /data/ path (and busy/stats/fixtures/dotfiles) is 404 on the organiser: {served}")
    r = dexec(ORG, "wget -S -q -O /dev/null --post-data=x http://127.0.0.1:8090/data/heat.json 2>&1 | grep HTTP/")
    check(" 403 " in r.stdout or " 405 " in r.stdout, f"organiser refuses POST: {r.stdout.strip()}")

    # The public side: nothing heat-related anywhere.
    ctx = ssl.create_default_context(cafile=CA)
    leaked = []
    for path in ("/heat.html", "/heat.json", "/data/heat.json", "/organiser/heat.html", "/organiser/data/heat.json",
                 "/org/heat.html", "/internal/organiser/heat.json", "/.run/internal/organiser/heat.json"):
        for host in ("efmesh.local", "org.efmesh.local"):
            code, body = get("https://127.0.0.1:10443" + path, ctx=ctx, host=host)
            if any(m in body for m in HEAT_MARKERS):
                leaked.append(f"{host}{path}")
    for path in ("/heat.html", "/heat.json", "/data/heat.json", "/api/heat"):
        code, body = get(SONORAN + path)
        if any(m in body for m in HEAT_MARKERS):
            leaked.append("sonoran" + path)
    check(not leaked, f"public site (443 router, 16 URLs) and Sonoran serve no organiser page or heat data: {leaked}")
    r = dexec("efmesh-site-1", "wget -q -T 3 -O - http://127.0.0.1:8090/data/heat.json 2>/dev/null; "
                               "wget -q -T 3 -O - http://127.0.0.1:8090/heat.html 2>/dev/null; echo end")
    check(r.returncode == 0 and r.stdout.strip() == "end",
          "the public site container cannot reach the organiser server (127.0.0.1:8090 from the site's namespace)")
    found = []
    for ct in ("efmesh-site-1", "efmesh-router-1", "efmesh-broker-1", TSDB):
        r = subprocess.run(["docker", "inspect", "-f", "{{range .Mounts}}{{.Name}}{{.Source}} {{end}}", ct],
                           capture_output=True, text=True)
        hit = [m for m in r.stdout.split() if "organiser" in m or "/.run/internal" in m]
        r = dexec(ct, "find / -xdev \\( -name 'heat*.json' -o -name 'heat.html' -o -path '*organiser*' \\) "
                      "2>/dev/null | head -3")
        if hit or r.stdout.strip():
            found.append(f"{ct}: {hit} {r.stdout.strip()}")
    check(not found, f"no other container mounts the export or holds heat files (site, router, broker, database): "
                     f"{found}")


def main() -> int:
    plan = json.loads((RUN / "seed-plan.json").read_text())
    ingest(plan)
    sonoran_nodes(plan)
    no_squad_pki(plan)
    busy_internal()
    sonoran_privacy(plan)
    cleanup_job(plan)
    organiser_heat()
    print(f"\nverify: {len(fails)} FAIL, {len(gaps)} GAP")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
