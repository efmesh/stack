#!/usr/bin/env python3
"""Synthetic festival traffic through the local broker, built with efmesh-ingest/tests/synth.py.

Paths exercised (TLS verified against the stack CA every time):
  - public `efgw` gateways on 8883 (msh/EF/...), duplicates of the same packets;
  - trusted camp gateways (`camp-sherwood`) on 8884 (msh/EFT/...);
  - one camp gateway through the 443 SNI router (haproxy -> mosquitto 8885);
  - forbidden traffic: `efgw` on PKI / a squad channel / another root (the ACL must refuse it), and the
    TEST-ONLY `rogue` login, which the broker does accept, on the same topics, so verify.py can prove
    Sonoran's login is never delivered it while the observer is.

Writes .run/seed-plan.json (expected numbers and node ids; nothing secret) for verify.py.
Run with efmesh-ingest's venv:  .venv/bin/python scripts/seed.py
"""
from __future__ import annotations

import json
import random
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
RUN = STACK / ".run"
INGEST_DIR = Path(__import__("os").environ.get("EFMESH_INGEST_DIR", STACK.parent / "efmesh-ingest"))
sys.path.insert(0, str(INGEST_DIR))
import paho.mqtt.client as mqtt  # noqa: E402
from meshtastic.protobuf import mesh_pb2, portnums_pb2  # noqa: E402

from efmesh_ingest.position import coarsen_i  # noqa: E402
from meshtastic.protobuf import telemetry_pb2  # noqa: E402
from tests import synth  # noqa: E402  (efmesh-ingest/tests/synth.py)

CA = str(RUN / "certs" / "ca.crt")
HOST, P_PUBLIC, P_CAMP, P_443 = "127.0.0.1", 18883, 18884, 10443
CAMP_SNI = "camp-mqtt.efmesh.local"
RC_NOT_AUTHORIZED = 135

PUBLIC_GWS = [f"!e5{n:06x}" for n in range(1, 5)]
CAMP_GWS = ["!ca5e0001", "!ca5e0002"]
CAMP_443_GW = "!ca5e0443"

# Stage centres from efmesh-ingest/config/stages.fake.geojson (fake geometry).
STAGES = {"Stage A (fake)": 70, "Stage B (fake)": 20, "Stage C (fake)": 3}
N_OPTOUT, OPTOUT_BASE = 3, 0x0FF0E500
EXACT_NODE = 0x0E8AC700            # stock firmware with "precise" ticked on the public primary (R2)
NODE_BASE = 0x0E500000


def _sni_resolver():
    """Resolve the camp SNI name to 127.0.0.1 in-process, so paho sends the real SNI (a hostname, not an IP)."""
    real = socket.getaddrinfo

    def gai(host, *a, **kw):
        return real(HOST if host == CAMP_SNI else host, *a, **kw)
    socket.getaddrinfo = gai


class Pub:
    """One MQTT v5 publisher; returns PUBACK reason codes so ACL refusals are visible."""

    def __init__(self, cid: str, user: str, port: int, host: str = HOST) -> None:
        self.acks: dict[int, int] = {}
        self.cv = threading.Condition()
        ok = threading.Event()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, protocol=mqtt.MQTTv5)
        c.tls_set_context(ssl.create_default_context(cafile=CA))
        c.username_pw_set(user, (RUN / "secrets" / f"{user}.pw").read_text().strip())
        c.max_inflight_messages_set(20)
        c.on_connect = lambda cl, u, f, rc, p: (rc.is_failure or ok.set())
        c.on_publish = self._acked
        c.connect(host, port, 30)
        c.loop_start()
        if not ok.wait(15):
            raise SystemExit(f"FAIL {cid} ({user}) could not connect to {host}:{port}")
        self.c = c

    def _acked(self, client, userdata, mid, rc, props) -> None:
        with self.cv:
            self.acks[mid] = rc.value
            self.cv.notify_all()

    def pub(self, items, rate: float = 15.0) -> list[int]:
        mids = []
        for t, p in items:
            mids.append(self.c.publish(t, p, qos=1).mid)
            time.sleep(1.0 / rate)   # stay under ingest's per-gateway bucket (20/s, burst 200)
        with self.cv:
            if not self.cv.wait_for(lambda: all(m in self.acks for m in mids), 120):
                raise SystemExit("FAIL missing PUBACKs")
            return [self.acks[m] for m in mids]

    def close(self) -> None:
        self.c.disconnect()
        self.c.loop_stop()


def stage_points() -> dict[str, tuple[float, float, float, float]]:
    gj = json.loads((INGEST_DIR / "config" / "stages.fake.geojson").read_text())
    out = {}
    for f in gj["features"]:
        ring = f["geometry"]["coordinates"][0]
        lons = [p[0] for p in ring]
        lats = [p[1] for p in ring]
        out[f["properties"]["name"]] = (min(lats), max(lats), min(lons), max(lons))
    return out


def data_nodeinfo(num: int, name: str) -> mesh_pb2.Data:
    u = mesh_pb2.User(id=f"!{num:08x}", long_name=name, short_name=name[-4:], hw_model=43)
    return mesh_pb2.Data(portnum=portnums_pb2.NODEINFO_APP, payload=u.SerializeToString(), bitfield=synth.OK_TO_MQTT)


def position_as_firmware(lat: float, lon: float, bits: int):
    """synth.data_position labels the precision but sends the exact value; firmware truncates to the cell
    centre before sending (PositionModule), so do that here (efmesh_ingest.position.coarsen_i is identical)."""
    d = synth.data_position(lat, lon, bits=bits)
    pos = mesh_pb2.Position()
    pos.ParseFromString(d.payload)
    pos.latitude_i, pos.longitude_i = coarsen_i(pos.latitude_i, bits), coarsen_i(pos.longitude_i, bits)
    d.payload = pos.SerializeToString()
    return d


def data_device_telemetry(rnd: random.Random):
    t = telemetry_pb2.Telemetry(time=int(time.time()), device_metrics=telemetry_pb2.DeviceMetrics(
        battery_level=rnd.randint(20, 100), voltage=3.9, channel_utilization=rnd.uniform(5, 40),
        air_util_tx=rnd.uniform(0.5, 4), uptime_seconds=rnd.randint(600, 90000)))
    return mesh_pb2.Data(portnum=portnums_pb2.TELEMETRY_APP, payload=t.SerializeToString(), bitfield=synth.OK_TO_MQTT)


def main() -> int:
    rnd = random.Random(2027)
    boxes = stage_points()
    pid = PID0 = (int(time.time()) % 100_000) * 10_000   # fresh packet ids every run (dedupe is real)
    plan = {"stages": {}, "public_nodes": [], "optout_nodes": [], "exact_node": f"!{EXACT_NODE:08x}",
            "forbidden_topics": [], "precision_forest_chat": 19}
    camp_items: dict[str, list] = {g: [] for g in CAMP_GWS + [CAMP_443_GW]}
    pub_items: dict[str, list] = {g: [] for g in PUBLIC_GWS}

    def emit(channel: str, node: int, data, trusted_gw: str, n_public: int = 2) -> None:
        nonlocal pid
        pid += 1
        pkt = synth.encrypted_packet(channel, node, pid, data)
        camp_items[trusted_gw].append(synth.trusted(synth.envelope(channel, trusted_gw, pkt,
                                                                   rssi=rnd.randint(-110, -60))))
        for g in rnd.sample(PUBLIC_GWS, n_public):                       # duplicates, as every node gateways
            pub_items[g].append(synth.envelope(channel, g, pkt, rssi=rnd.randint(-115, -70)))

    k = 0
    for stage, n in STAGES.items():
        s, nn, w, e = boxes[stage]
        gw = CAMP_GWS[0] if stage != "Stage C (fake)" else CAMP_GWS[1]
        ids = []
        for _ in range(n):
            k += 1
            node = NODE_BASE + k
            # A third of the stage-A crowd is heard by the camp gateway that reaches us through 443.
            tgw = CAMP_443_GW if (stage == "Stage A (fake)" and k % 3 == 0) else gw
            lat, lon = rnd.uniform(s, nn), rnd.uniform(w, e)
            emit("MediumFast", node, data_nodeinfo(node, f"EF node {k:03d}"), tgw)
            # forest-chat: the EF build's coarse copy, 19 bits; firmware already truncated it.
            emit("forest-chat", node, position_as_firmware(lat, lon, 19), tgw)
            emit("MediumFast", node, data_device_telemetry(rnd), tgw)
            if k % 4 == 0:
                emit("MediumFast", node, synth.data_text(f"synthetic hello {k}"), tgw)
            ids.append(f"!{node:08x}")
        plan["stages"][stage] = ids
        plan["public_nodes"] += ids

    # Opted out (OK-to-MQTT off): a gateway's own packets still reach MQTT (MQTT.cpp !isFromUs).
    for i in range(N_OPTOUT):
        node = OPTOUT_BASE + i
        d = position_as_firmware(43.703, -86.347, 19)
        d.bitfield = 0
        emit("forest-chat", node, d, CAMP_GWS[0], n_public=1)
        plan["optout_nodes"].append(f"!{node:08x}")
    # Exact position on the public primary (stock 2.7 node with precise ticked).
    emit("MediumFast", EXACT_NODE, synth.data_position(43.70312345, -86.36712345, bits=32), CAMP_GWS[0])

    # Forbidden: PKI DM topic, a squad channel, another root, map reports.
    forbidden = [f"msh/EF/2/e/PKI/{PUBLIC_GWS[0]}", f"msh/EF/2/e/FamilySquad/{PUBLIC_GWS[0]}",
                 f"msh/US/2/e/LongFast/{PUBLIC_GWS[0]}", "msh/EF/2/map/", f"msh/EFT/2/e/PKI/{CAMP_GWS[0]}"]
    plan["forbidden_topics"] = forbidden
    pkt = synth.encrypted_packet("MediumFast", NODE_BASE + 1, 99999, synth.data_text("forbidden"))
    payload = synth.envelope("MediumFast", PUBLIC_GWS[0], pkt)[1]

    stats = RUN / "internal" / "stats.json"
    plan["ingest_baseline"] = json.loads(stats.read_text()) if stats.exists() else {}
    _sni_resolver()
    t0 = time.time()
    results = {}
    # Public gateways first? No: trusted copies first is not required; publish all in parallel threads.
    threads = []

    def run(name, user, port, gwid, items, host=HOST):
        p = Pub(f"seed-{gwid}", user, port, host)
        rcs = p.pub(items)
        p.close()
        results[name] = rcs

    for g in CAMP_GWS:
        threads.append(threading.Thread(target=run, args=(g, "camp-sherwood", P_CAMP, g, camp_items[g])))
    threads.append(threading.Thread(target=run, args=(CAMP_443_GW, "camp-sherwood", P_443, CAMP_443_GW,
                                                      camp_items[CAMP_443_GW], CAMP_SNI)))
    for g in PUBLIC_GWS:
        threads.append(threading.Thread(target=run, args=(g, "efgw", P_PUBLIC, g, pub_items[g])))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Forbidden, as the public gateway login: every one must come back NOT AUTHORIZED.
    p = Pub("seed-forbidden-efgw", "efgw", P_PUBLIC)
    results["efgw_forbidden"] = p.pub([(t, payload) for t in forbidden[:4]])
    p.close()
    p = Pub("seed-forbidden-camp", "camp-sherwood", P_CAMP)
    results["camp_forbidden"] = p.pub([(forbidden[4], payload)])
    p.close()
    # The rogue (test-only) login gets them accepted, so they are on the broker for real.
    p = Pub("seed-rogue", "rogue", P_PUBLIC)
    results["rogue_forbidden"] = p.pub([(t, payload) for t in forbidden])
    p.close()

    sent = {g: len(v) for g, v in {**camp_items, **pub_items}.items()}
    ok_pub = all(rc < 128 for g in sent for rc in results[g])
    plan["sent"] = sent
    plan["sent_total"] = sum(sent.values())
    plan["unique_packets"] = pid - PID0
    plan["acks_ok"] = ok_pub
    plan["efgw_forbidden_rcs"] = results["efgw_forbidden"]
    plan["camp_forbidden_rcs"] = results["camp_forbidden"]
    plan["rogue_forbidden_rcs"] = results["rogue_forbidden"]
    plan["seeded_at"] = t0
    # Every real id in the synthetic data (nodes AND public gateway ids): none may reach Sonoran (msh/EFS
    # carries daily pseudonyms; trusted camp gateway ids are allowed by design). Names: "EF node NNN".
    plan["real_ids"] = sorted(set(plan["public_nodes"] + plan["optout_nodes"] + [plan["exact_node"]] + PUBLIC_GWS
                                  + ["!0e5fffff", "!0e5ffffe"]))
    plan["camp_gateways"] = CAMP_GWS + [CAMP_443_GW]
    plan["name_prefix"] = "EF node "
    # Keep verify's control nodes from earlier runs: they stay in the database until `make down-volumes`,
    # so a re-seed that forgot them made verify expect too few nodes on the map.
    prev = RUN / "seed-plan.json"
    if prev.exists():
        old = json.loads(prev.read_text())
        # control_nodes only: verify_controls counts packets since THIS seed's ingest baseline.
        if "control_nodes" in old:
            plan["control_nodes"] = old["control_nodes"]
    (RUN / "seed-plan.json").write_text(json.dumps(plan, indent=1))
    print(f"seed: {plan['unique_packets']} unique packets, {plan['sent_total']} envelopes "
          f"({len(plan['public_nodes'])} public nodes, {N_OPTOUT} opted out, 1 exact-position node), "
          f"{time.time() - t0:.1f} s; all accepted: {ok_pub}")
    print(f"seed: efgw forbidden PUBACKs {results['efgw_forbidden']}, camp PKI {results['camp_forbidden']}, "
          f"rogue (test-only) {results['rogue_forbidden']}")
    refused = all(rc == RC_NOT_AUTHORIZED for rc in results["efgw_forbidden"] + results["camp_forbidden"])
    return 0 if ok_pub and refused else 1


if __name__ == "__main__":
    sys.exit(main())
