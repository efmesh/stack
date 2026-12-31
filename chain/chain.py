#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 EF Mesh contributors.
"""The whole EF Mesh chain, end to end, on this machine (chain/run.sh starts everything; run that).

    EF-setup nodes (real EF firmware, simulated radio) -> the mesh (this script is the air) -> squad mates
    see each other -> every sharing node's phone uplinks what its node hands it -> the EF broker (ACL, TLS)
    -> efmesh-ingest (allowlist, decrypt, dedupe, coarsen, busy) -> the sanitized root msh/EFS -> Sonoran.

The nodes are efmesh-firmware ef27 meshtasticd (macOS native, SimRadio, loopback only), set up with
efmesh-setup's own rules (chain/setup.mjs). SimRadio hands every packet it would transmit to the API as a
SIMULATOR_APP frame; this script is the air between them (links below) and plays each node's phone:
  * the air: a frame goes only to the sender's neighbours. A frame on a channel the receiver has (same name and
    key) is delivered on the receiver's own index for that channel; on a channel it lacks, it is re-encrypted
    with the sender's channel key and delivered as ciphertext, as LoRa would (SimRadio itself hands over
    decoded packets, so without this a node with a different channel list would "hear" squads it has no key for).
  * the phone uplink ("MQTT via phone", the EF default for nodes without Wi-Fi): every mqttClientProxyMessage
    a node hands its phone is published to the local broker with the shared efgw login over verified TLS.
    Sim correction: a node uplinks a packet it RELAYED as plaintext here (SimRadio delivered it decoded); on air
    it would hold ciphertext, so the phone re-encrypts those with the public channel key before publishing
    (counted in the report). A plaintext packet on any non-public channel is published as is (and fails a check).
Nothing goes to any radio or internet broker: all traffic is 127.0.0.1.

Run with efmesh-ingest's venv (paho, meshtastic protobufs):  ../efmesh-ingest/.venv/bin/python chain/chain.py
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import random
import socket
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
RUN = STACK / ".run"
APP = Path(os.environ.get("EFMESH_APP_DIR", STACK.parent / "efmesh-app"))
INGEST_DIR = Path(os.environ.get("EFMESH_INGEST_DIR", STACK.parent / "efmesh-ingest"))
sys.path.insert(0, str(INGEST_DIR))
sys.path.insert(0, str(APP / "sim"))
sys.path.insert(0, str(APP / "sim" / "ef"))
import paho.mqtt.client as mqtt  # noqa: E402
from meshtastic.protobuf import mesh_pb2, mqtt_pb2, portnums_pb2  # noqa: E402

from efmesh_ingest import crypto  # noqa: E402
from efmesh_ingest.position import coarsen_i  # noqa: E402
import smoke  # noqa: E402  (efmesh-app sim: framing, protobuf field codec, Node)
import efsim  # noqa: E402  (efmesh-app sim/ef: the Air pump, admin helpers)
from smoke import f_bytes, f_fixed32, f_varint  # noqa: E402

CA = str(RUN / "certs" / "ca.crt")
BROKER = ("127.0.0.1", 18883)
CAMP_BROKER = ("127.0.0.1", 18884)
CAMP_LOGIN = "camp-sherwood"        # the local test camp login (config/broker/acl.test)
ACL = RUN / "broker" / "acl"
SONORAN = "http://127.0.0.1:18000"
STATUS = "http://127.0.0.1:18787"
PORT_SIM = portnums_pb2.PortNum.SIMULATOR_APP
PORT_TEXT, PORT_POS, PORT_NODEINFO = 1, 3, 4
PUBLIC = {"MediumFast": base64.b64encode(bytes([1])).decode(), "forest-chat": "oU03W9b8s0vpL0IjhBIIHZtuW/sHui3QDhmlaOLflkk=",
          "Weather": "Ww=="}
PUB_GW = "!00707562"           # every public gateway in the sanitized feed (efmesh-ingest sanitize.py)

# Who is where. Stage A (fake) in efmesh-ingest config/stages.fake.geojson is lat 43.700-43.706,
# lon -86.370..-86.364; each node sits in its own 19-bit cell (~90 x 65 m). G is a camp gateway outside it.
PLACES = {"A": (43.70110, -86.36880), "B": (43.70250, -86.36880), "C": (43.70390, -86.36880),
          "D": (43.70110, -86.36580), "E": (43.70250, -86.36580), "O": (43.70390, -86.36580),
          "G": (43.69200, -86.38200)}
# Radio range: the stage crowd hears each other; the camp gateway G hears only E (so everything from the
# stage reaches G through E's relay, hop_limit 3 -> 2).
CROWD = ["A", "B", "C", "D", "E", "O"]
LINKS = {n: [m for m in CROWD if m != n] for n in CROWD}
LINKS["E"].append("G")
LINKS["G"] = ["E"]

results: list[tuple[str, bool, str]] = []


def check(link: str, ok: bool, msg: str) -> None:
    ok = bool(ok)
    results.append((link, ok, msg))
    print(("PASS " if ok else "FAIL ") + f"[{link}] {msg}", flush=True)


def note(link: str, msg: str) -> None:
    results.append((link, None, msg))
    print(f"NOTE [{link}] {msg}", flush=True)


def get(url: str, token: str | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def secret(name: str) -> str:
    return (RUN / "secrets" / name).read_text().strip()


def key_of(psk: bytes) -> bytes:
    return crypto.expand_psk(base64.b64encode(psk).decode())


def name_of(ch: dict) -> str:
    return ch["name"] or "MediumFast"      # blank primary = the preset name (Channels::getName)


# ---------------------------------------------------------------- the air between the nodes
class ChainAir(efsim.Air):
    def __init__(self, nodes, links):
        super().__init__(nodes)
        self.links = links
        self.tables = {n: {} for n in nodes}     # name -> {index: (channel name, key)}
        self.delivered = {"same": 0, "ciphertext": 0, "carried": 0}
        self.rxfull = {n: [] for n in nodes}

    def set_table(self, name, chans):
        self.tables[name] = {i: (name_of(c), key_of(c["psk"])) for i, c in chans.items() if c["role"] != 0}

    def _for(self, sender, receiver, raw):
        mp = mesh_pb2.MeshPacket.FromString(raw)
        c = mesh_pb2.Compressed.FromString(mp.decoded.payload)
        if c.portnum == portnums_pb2.PortNum.UNKNOWN_APP:          # SimRadio carried ciphertext (PKI or unknown)
            self.delivered["carried"] += 1
            return raw
        nm, key = self.tables[sender].get(mp.channel, (None, None))
        if nm is None:
            return None
        for ri, (rn, rk) in self.tables[receiver].items():
            if rn == nm and rk == key:
                mp.channel = ri
                self.delivered["same"] += 1
                return mp.SerializeToString()
        inner = mesh_pb2.Data()
        inner.CopyFrom(mp.decoded)
        inner.portnum, inner.payload = c.portnum, c.data
        ct = crypto.aes_ctr(key, getattr(mp, "from"), mp.id, inner.SerializeToString())
        mp.channel = crypto.channel_hash(nm, key)
        mp.decoded.payload = mesh_pb2.Compressed(portnum=portnums_pb2.PortNum.UNKNOWN_APP, data=ct).SerializeToString()
        self.delivered["ciphertext"] += 1
        return mp.SerializeToString()

    def _packet(self, name, raw):
        p = smoke.parse(raw)
        d = smoke.parse(smoke.one(p, smoke.MP_DECODED, b"")) if smoke.MP_DECODED in p else None
        if d is not None and smoke.one(d, smoke.D_PORTNUM) == PORT_SIM:
            c = smoke.parse(smoke.one(d, smoke.D_PAYLOAD, b""))
            self.tap.append({"t": time.time(), "node": name, "from": smoke.one(p, smoke.MP_FROM, 0),
                             "to": smoke.one(p, smoke.MP_TO, 0), "id": smoke.one(p, smoke.MP_ID, 0),
                             "channel": smoke.one(p, smoke.MP_CHANNEL, 0), "hop_limit": smoke.one(p, smoke.MP_HOP_LIMIT, 0),
                             "portnum": smoke.one(c, 1, 0), "payload": smoke.one(c, 2, b"")})
            for other in self.links.get(name, []):
                onode = self.nodes[other]
                if not onode.sock or not self.tables[other]:
                    continue
                out = self._for(name, other, raw)
                if out is not None:
                    try:
                        onode.send(f_bytes(smoke.TR_PACKET, out))
                    except OSError:
                        pass
        elif d is not None:
            mp = mesh_pb2.MeshPacket.FromString(raw)
            self.rxfull[name].append({"t": time.time(), "from": getattr(mp, "from"), "to": mp.to, "channel": mp.channel,
                                      "portnum": mp.decoded.portnum, "payload": mp.decoded.payload, "pki": mp.pki_encrypted,
                                      "hop_limit": mp.hop_limit, "hop_start": mp.hop_start})


# ---------------------------------------------------------------- the phones' uplink + broker watchers
def camp_bind(gw: str, acl_before: str | None) -> str:
    """Bind the test camp login to the camp gateway G's node id for this run, the way a camp is added
    (efmesh-broker config/acl: one block per camp, 3 topic lines per gateway id), and reload the broker.
    With acl_before: put the ACL back as it was. The node id is only known after setup (it is derived
    from the node's fresh public key), so it can't be in acl.test."""
    import subprocess
    before = ACL.read_text()
    if acl_before is None:
        block = "".join(f"topic write msh/EFT/2/e/{c}/{gw}\n" for c in PUBLIC)
        ACL.write_text(before + f"\n# chain test (chain/chain.py), removed after the run\nuser {CAMP_LOGIN}\n{block}")
    else:
        ACL.write_text(acl_before)
    subprocess.run(["docker", "kill", "-s", "HUP", "efmesh-broker-1"], check=True, capture_output=True)
    time.sleep(1.5)
    return before


def tls_client(user: str, cid: str, broker=BROKER) -> mqtt.Client:
    cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, protocol=mqtt.MQTTv5)
    cl.username_pw_set(user, secret(f"{user}.pw"))
    cl.tls_set(ca_certs=CA, cert_reqs=ssl.CERT_REQUIRED)
    cl.connect(*broker)
    cl.loop_start()
    return cl


def watcher(user: str) -> tuple[mqtt.Client, list]:
    got: list = []
    cl = tls_client(user, f"chain-{user}-{random.randint(0, 1 << 30):x}")
    cl.on_message = lambda c, u, m: got.append((time.time(), m.topic, bytes(m.payload)))
    time.sleep(1)
    cl.subscribe("msh/#", qos=0)
    return cl, got


class Phones:
    """Each sharing node's phone: publishes what its node hands it, with the shared efgw login."""

    def __init__(self):
        self.cl = tls_client("efgw", f"chain-phones-{random.randint(0, 1 << 30):x}")
        # the camp gateway's own connection (a camp node on Wi-Fi uses its camp login on 8884)
        self.camp = tls_client(CAMP_LOGIN, f"chain-camp-{random.randint(0, 1 << 30):x}", CAMP_BROKER)
        self.sent: list[dict] = []        # published
        self.handed: list[dict] = []      # everything the nodes handed their phones
        self.reencrypted = 0
        self.seen = {}

    def pump(self, air: ChainAir):
        for name, items in air.mqtt.items():
            for m in items[self.seen.get(name, 0):]:
                self.publish(name, m["topic"], m["data"])
            self.seen[name] = len(items)

    def publish(self, node, topic, data):
        """The app's uplink gates (efmesh-app spec/PROTOCOL.md "Uplink gates"), then publish."""
        env = mqtt_pb2.ServiceEnvelope.FromString(data)
        rec = {"node": node, "topic": topic, "channel_id": env.channel_id, "from": getattr(env.packet, "from"),
               "plaintext": env.packet.WhichOneof("payload_variant") == "decoded", "reencrypted": False, "dropped": None}
        self.handed.append(rec)
        if env.channel_id not in PUBLIC:
            rec["dropped"] = "PKI" if env.channel_id == "PKI" else "not EF public set"
            return
        if env.packet.pki_encrypted:
            rec["dropped"] = "PKI DM"
            return
        if not topic.endswith(f"/2/e/{env.channel_id}/{env.gateway_id}"):
            rec["dropped"] = "topic mismatch"
            return
        key = crypto.expand_psk(PUBLIC[env.channel_id])
        if rec["plaintext"]:
            # sim correction (module docstring): on air this relayed packet would be ciphertext
            ct = crypto.aes_ctr(key, rec["from"], env.packet.id, env.packet.decoded.SerializeToString())
            env.packet.encrypted = ct
            env.packet.channel = crypto.channel_hash(env.channel_id, key)
            data, rec["reencrypted"] = env.SerializeToString(), True
            self.reencrypted += 1
        if env.packet.channel != crypto.channel_hash(env.channel_id, key):
            rec["dropped"] = "channel hash"
            return
        (self.camp if topic.startswith("msh/EFT/") else self.cl).publish(topic, data, qos=1)
        self.sent.append(rec)


def decrypt_env(payload: bytes):
    """(envelope, Data or None) for an msh/EF envelope, with the published channel keys."""
    try:
        env = mqtt_pb2.ServiceEnvelope.FromString(payload)
    except Exception:
        return None, None
    p = env.packet
    if p.WhichOneof("payload_variant") == "decoded":
        return env, p.decoded
    key = crypto.expand_psk(PUBLIC[env.channel_id]) if env.channel_id in PUBLIC else None
    if key is None:
        return env, None
    d = mesh_pb2.Data()
    try:
        d.ParseFromString(crypto.aes_ctr(key, getattr(p, "from"), p.id, p.encrypted))
    except Exception:
        return env, None
    return env, d


def text_packet(to, channel, text, want_ack=False):
    pid = smoke.new_id()
    return f_bytes(smoke.TR_PACKET, f_fixed32(smoke.MP_TO, to) + f_varint(smoke.MP_CHANNEL, channel) + f_fixed32(smoke.MP_ID, pid)
                   + f_varint(smoke.MP_HOP_LIMIT, 3) + (f_varint(10, 1) if want_ack else b"")
                   + f_bytes(smoke.MP_DECODED, f_varint(smoke.D_PORTNUM, PORT_TEXT) + f_bytes(smoke.D_PAYLOAD, text.encode())))


def fc_index(air, n):
    return next(i for i, (nm, _) in air.tables[n].items() if nm == "forest-chat")


def pos_of(payload: bytes):
    q = mesh_pb2.Position.FromString(payload)
    return q.latitude_i, q.longitude_i, q.precision_bits


# ---------------------------------------------------------------- run
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--setup", required=True, help="JSON written by run.sh: {name: setup.mjs output}")
    ap.add_argument("--dir", required=True, help="chain node dir (ports)")
    ap.add_argument("--json", help="write the results here")
    args = ap.parse_args()
    setup = json.loads(Path(args.setup).read_text())
    nums = {n: s["num"] for n, s in setup.items()}
    names_of = {v: k for k, v in nums.items()}
    squad_name = next(c["name"] for c in setup["A"]["channels"] if c["i"] == 1)
    marks = {k: f"chain-{k}-{random.randint(0, 1 << 30):08x}" for k in ("squad", "squadB", "dm", "dm0", "forest", "primary")}

    # ---- 1. setup: efmesh-setup's own checker, after its own one-click plan
    for n, s in setup.items():
        bad = [f for f in s["after"] if f["sev"] == "red"]
        check("1 setup", not bad, f"{n}: efmesh-setup check() after planEfSetup: {len(s['after'])} findings "
              f"({[f['id'] for f in s['after']]}), before: {[f['id'] for f in s['before']]}")
    for n, s in setup.items():
        chans = [(c["i"], c["name"] or "<blank>", c["prec"], c["up"]) for c in s["channels"]]
        names = [c["name"] for c in s["channels"]]
        squad = n in ("A", "B")
        want = ["", squad_name, "forest-chat", "Weather"] if squad else ["", "forest-chat", "Weather"]
        share = n != "O"
        okc = (names == want and s["preset"] == 4 and s["hopLimit"] == 3 and bool(s["okToMqtt"]) == share
               and all(c["up"] == (share and c["name"] in ("", "forest-chat", "Weather")) for c in s["channels"])
               and all(c["prec"] == (32 if c["name"] == squad_name else 19 if (c["name"] == "forest-chat" and share) else 0)
                       for c in s["channels"]))
        check("1 setup", okc, f"{n}: MediumFast, hops 3, OK-to-MQTT {s['okToMqtt']}, channels {chans}")
    for n, root in (("A", "msh/EF"), ("C", "msh/EF"), ("G", "msh/EFT")):
        m = setup[n]["mqtt"]
        check("1 setup", m == {"enabled": True, "proxy": True, "root": root, "encryption": True, "json": False, "tls": True},
              f"{n}: MQTT gateway {m}")
    check("1 setup", setup["O"]["mqtt"]["enabled"] is False and setup["O"]["mqtt"]["proxy"] is False,
          f"O (opted out): MQTT {setup['O']['mqtt']}")
    check("1 setup", setup["B"]["channels"][1]["psk"] == setup["A"]["channels"][1]["psk"] and setup["A"]["invite"],
          "B joined A's squad from A's invite link (squadsFromLink), same name and key")

    # ---- the air, the phones, the watchers
    ports = {n: int((Path(args.dir) / n / "port").read_text()) for n in nums}
    nodes = {n: smoke.Node(n, "127.0.0.1", ports[n]) for n in nums}
    air = ChainAir(nodes, LINKS)
    stats0 = json.loads((RUN / "internal" / "stats.json").read_text())
    gw_id = f"!{nums['G']:08x}"
    acl_before = camp_bind(gw_id, None)
    try:
        return chain(args, setup, nums, names_of, squad_name, marks, nodes, air, stats0, gw_id)
    finally:
        camp_bind(gw_id, acl_before)


def chain(args, setup, nums, names_of, squad_name, marks, nodes, air, stats0, gw_id) -> int:
    obs_cl, obs = watcher("observer")
    son_cl, son = watcher("sonoran")
    phones = Phones()
    time.sleep(1)
    for n in nums:   # channel tables from the setup read-back, so the air forwards from its first frame
        air.set_table(n, {c["i"]: {"role": 1, "name": c["name"], "psk": base64.b64decode(c["psk"])} for c in setup[n]["channels"]})
    t0 = time.time()
    air.run(2)
    for n in nums:
        _, _, chans, _, info = air.config(n)
        air.set_table(n, chans)
        assert info["num"] == nums[n], (n, info)

    def run(secs):
        end = time.time() + secs
        while time.time() < end:
            air.step()
            phones.pump(air)

    # NodeInfo exchange (keys for DMs, names): heartbeat nonce 1 = "send my NodeInfo now" (sim/ef RESULTS finding 2).
    # Each node sent one at boot after its setup reboot, while no air was running (lost: a sim artifact), and one
    # when the air connected (some neighbours may not have been connected yet); the firmware allows one per 60 s.
    run(max(0.0, 62 - (time.time() - t0)))
    for n in nums:
        nodes[n].send(f_bytes(smoke.TR_HEARTBEAT, f_varint(1, 1)))
        run(1.5)
    run(8)
    # positions: each node's fixed position, as the phone's GPS would set it
    for n in nums:
        lat, lon = PLACES[n]
        nodes[n].admin(f_bytes(efsim.AM_SET_FIXED_POSITION, efsim.position_payload(int(lat * 1e7), int(lon * 1e7))), nums[n])
        run(2.5)
    run(10)
    # squad messages both ways, a DM, forest-chat and primary text
    nodes["A"].send(text_packet(smoke.BROADCAST, 1, marks["squad"]))
    run(2)
    nodes["B"].send(text_packet(smoke.BROADCAST, 1, marks["squadB"]))
    run(2)
    nodes["A"].send(text_packet(nums["B"], 1, marks["dm"], want_ack=True))          # EF app: the squad's slot
    run(3)
    nodes["C"].send(text_packet(nums["D"], 0, marks["dm0"], want_ack=True))         # stock app: slot 0
    run(3)
    nodes["C"].send(text_packet(smoke.BROADCAST, fc_index(air, "C"), marks["forest"]))
    run(2)
    nodes["D"].send(text_packet(smoke.BROADCAST, 0, marks["primary"]))
    run(15)
    t_mesh = time.time()

    # ---- 2. mesh: squad mates, DMs, relays, coarse positions for the phones' busy estimate
    rx = air.rxfull
    sq = {n: next((i for i, (nm, _) in air.tables[n].items() if nm == squad_name), None) for n in nums}
    fc = {n: next(i for i, (nm, _) in air.tables[n].items() if nm == "forest-chat") for n in nums}
    exact = {n: (int(PLACES[n][0] * 1e7), int(PLACES[n][1] * 1e7)) for n in nums}

    def positions(at, frm, ch):
        return [pos_of(r["payload"]) for r in rx[at] if r["from"] == nums[frm] and r["portnum"] == PORT_POS and r["channel"] == ch]

    def texts(at, ch=None):
        return [r for r in rx[at] if r["portnum"] == PORT_TEXT and (ch is None or r["channel"] == ch)]

    bpos = positions("B", "A", sq["B"])
    check("2 squad", any((la, lo) == exact["A"] for la, lo, _ in bpos),
          f"B's phone has A's EXACT position on the squad channel ({len(bpos)} packets, bits {sorted({b for *_, b in bpos})})")
    apos = positions("A", "B", sq["A"])
    check("2 squad", any((la, lo) == exact["B"] for la, lo, _ in apos), f"A's phone has B's exact position on the squad ({len(apos)})")
    check("2 squad", any(r["payload"] == marks["squad"].encode() for r in texts("B", sq["B"])), "B's phone got A's squad message")
    check("2 squad", any(r["payload"] == marks["squadB"].encode() for r in texts("A", sq["A"])), "A's phone got B's squad message")
    leak = {n: [r for r in rx[n] if marks["squad"].encode() in r["payload"] or marks["squadB"].encode() in r["payload"]]
            for n in ("C", "D", "E", "O", "G")}
    check("2 squad", not any(leak.values()), "no node outside the squad shows a squad message (C, D, E, O, G)")
    sqx = {n: [r for r in rx[n] if r["portnum"] == PORT_POS and r["from"] in (nums["A"], nums["B"]) and pos_of(r["payload"])[2] in (0, 32)]
           for n in ("C", "D", "E", "O", "G")}
    check("2 squad", not any(sqx.values()), "no node outside the squad has an exact position of A or B")
    dm = [r for r in rx["B"] if r["payload"] == marks["dm"].encode()]
    check("2 DM", bool(dm) and dm[0]["from"] == nums["A"], f"B got A's DM (pki_encrypted={dm[0]['pki'] if dm else None})")
    check("2 DM", bool(dm) and dm[0]["pki"], "the DM arrived PKI-encrypted (the radios swapped keys through NodeInfo)")
    tapdm = [e for e in air.tap if e["from"] == nums["A"] and e["to"] == nums["B"] and e["node"] == "A"]
    plain = [e for e in tapdm if marks["dm"].encode() in e["payload"] and e["channel"] != sq["A"]]
    check("2 DM", tapdm and any(e["portnum"] == 0 for e in tapdm) and not plain,
          f"on the air A's DM is PKI ciphertext ({sum(1 for e in tapdm if e['portnum'] == 0)} frames), never readable on another slot")
    dm0 = [r for r in rx["D"] if r["payload"] == marks["dm0"].encode()]
    note("2 DM", f"stock-app DM on slot 0 (C -> D): delivered {bool(dm0)}, pki_encrypted={dm0[0]['pki'] if dm0 else None}")
    others = [n for n in nums if n not in ("A", "B") and any(marks["dm"].encode() in r["payload"] for r in rx[n])]
    check("2 DM", not others, f"no other phone shows the DM text ({others})")
    gfc = {names_of.get(r["from"]): pos_of(r["payload"]) for r in rx["G"] if r["portnum"] == PORT_POS and r["channel"] == fc["G"]}
    want_fc = {"A", "B", "C", "D", "E"}
    got_g = {n for n in gfc if n and n != "G"}
    check("2 coarse", len(got_g - {"E"}) >= 2, f"G (camp, hears only E) has forest-chat positions from {sorted(got_g)} "
          f"via E's relay (phones' busy estimate input)")
    try:
        elog = (Path(args.dir) / "E" / "log").read_text(errors="replace")
        rs = sum(1 for line in elog.splitlines() if "[REPEATSCALE] drop own rebroadcast" in line and "port=3" in line)
    except OSError:
        rs = None
    note("2 coarse", f"positions G missed: {sorted(want_fc - got_g)}; E (the only bridge) dropped {rs} of its own position "
         "rebroadcasts after hearing a duplicate (EF firmware REPEATSCALE): a phone that hears the crowd through one "
         "relay sees only part of it")
    check("2 coarse", all(b == 19 for *_, b in gfc.values()) and gfc and "O" not in gfc,
          f"every forest-chat position at G is 19 bits {sorted({b for *_, b in gfc.values()})}; none from O (opted out)")
    for at in ("B", "D"):
        heard = {names_of.get(r["from"]) for r in rx[at] if r["portnum"] == PORT_POS and r["channel"] == fc[at]
                 and pos_of(r["payload"])[2] == 19}
        exp = want_fc - {at}
        check("2 coarse", exp <= heard, f"{at}'s phone hears 19-bit forest-chat positions from {sorted(x for x in heard if x)} (want {sorted(exp)})")
    relayed = [r for r in rx["G"] if r["from"] == nums["A"]]
    check("2 relay", bool(relayed) and all(r["hop_limit"] < r["hop_start"] for r in relayed),
          f"A's packets reach G only through a relay (hop_limit/hop_start {sorted({(r['hop_limit'], r['hop_start']) for r in relayed})})")
    opos = [e for e in air.tap if e["from"] == nums["O"] and e["portnum"] == PORT_POS]
    check("2 opt-out", not opos, f"O (opted out, forest-chat position off) put {len(opos)} position packets on the air")
    pub0 = [e for e in air.tap if e["portnum"] == PORT_POS and e["channel"] == 0 and e["from"] in nums.values()]
    check("2 primary", not pub0, f"no position on the public primary ({len(pub0)})")
    note("2 air", f"deliveries {air.delivered}; tap frames {len(air.tap)}")

    # ---- 3. phones -> broker: what reached msh/EF
    run(3)
    phones.pump(air)
    time.sleep(3)
    by_node = {}
    for s in phones.sent:
        by_node.setdefault(s["node"], 0)
        by_node[s["node"]] += 1
    handed_o = sum(1 for h in phones.handed if h["node"] == "O")
    check("3 uplink", all(by_node.get(n, 0) > 0 for n in ("A", "B", "C", "D", "E", "G")),
          f"every sharing node's phone uplinked: {by_node}")
    check("3 uplink", handed_o == 0, f"the opted-out node handed its phone nothing to uplink ({handed_o})")
    handed = sorted({h["channel_id"] for h in phones.handed})
    check("3 uplink", squad_name not in handed and set(handed) <= set(PUBLIC) | {"PKI"},
          f"the firmware handed the phones only public channels (+ PKI DMs), never the squad: {handed}")
    drops = {}
    for h in phones.handed:
        if h["dropped"]:
            drops[h["dropped"]] = drops.get(h["dropped"], 0) + 1
    check("3 uplink", set(drops) <= {"PKI", "PKI DM"}, f"app uplink gates dropped only PKI DMs: {drops}")
    note("3 uplink", f"{len(phones.sent)} uplinks, {phones.reencrypted} relayed packets re-encrypted by the phone (sim correction)")
    ef = [(t, tp, pl) for t, tp, pl in obs if tp.startswith(("msh/EF/", "msh/EFT/")) and t >= t0]
    n_eft = sum(1 for _, tp, _ in ef if tp.startswith("msh/EFT/"))
    check("3 broker", n_eft > 0 and all(tp.endswith("/" + gw_id) for _, tp, _ in ef if tp.startswith("msh/EFT/")),
          f"the camp gateway G published {n_eft} envelopes on msh/EFT with its camp login (port 8884)")
    check("3 broker", len(ef) >= len(phones.sent) * 0.95 and ef, f"observer saw {len(ef)} envelopes on msh/EF (published {len(phones.sent)})")
    bad_topics = sorted({tp.rsplit("/", 1)[0] for _, tp, _ in obs if not any(tp.startswith(f"msh/{r}/2/e/{c}/")
                         for r in ("EF", "EFT", "EFS") for c in PUBLIC)})
    check("3 broker", not bad_topics, f"no topic outside msh/EF|EFS public channels reached the broker: {bad_topics}")
    fines, squad_hits, dm_hits, opt_hits, plains = [], 0, 0, 0, 0
    for _, tp, pl in ef:
        env, d = decrypt_env(pl)
        if env is None:
            continue
        if env.packet.WhichOneof("payload_variant") == "decoded":
            plains += 1
        if squad_name.encode() in pl or env.channel_id == squad_name:
            squad_hits += 1
        if d is not None:
            if marks["squad"].encode() in d.payload or marks["squadB"].encode() in d.payload:
                squad_hits += 1
            if marks["dm"].encode() in d.payload:
                dm_hits += 1
            if d.portnum == PORT_POS:
                la, lo, b = pos_of(d.payload)
                if b == 0 or b > 19:
                    fines.append((names_of.get(getattr(env.packet, "from")), b))
        if getattr(env.packet, "from") == nums["O"] and d is not None and d.portnum != PORT_NODEINFO:
            opt_hits += 1
        for n, (la, lo) in exact.items():
            if la.to_bytes(4, "little", signed=True) + b"" in pl and lo.to_bytes(4, "little", signed=True) in pl:
                fines.append((n, "exact bytes"))
    check("3 broker", squad_hits == 0, f"no squad name, squad message or squad channel on the broker ({squad_hits})")
    check("3 broker", dm_hits == 0, f"the EF-app DM (squad slot) never reached the broker ({dm_hits})")
    dm0_hits = sum(1 for _, tp, pl in ef if (lambda e_d: e_d[1] is not None and marks["dm0"].encode() in e_d[1].payload)(decrypt_env(pl)))
    note("3 broker", f"stock-app DM on slot 0: {dm0_hits} copies reached the broker on MediumFast "
         "(0 = PKI worked; >0 = keys not swapped yet, the firmware fell back to the public primary key and uplinked it)")
    check("3 broker", not fines, f"every position on the broker is <= 19 bits; no exact coordinates anywhere ({fines[:5]})")
    check("3 broker", plains == 0, f"every envelope on msh/EF is ciphertext (encryption on) ({plains} plaintext)")
    fc_text = sum(1 for _, tp, pl in ef if (lambda e_d: e_d[1] is not None and e_d[1].payload == marks["forest"].encode())(decrypt_env(pl)))
    check("3 broker", fc_text > 0, f"positive control: C's forest-chat message reached the broker ({fc_text} copies, encrypted)")
    o_own = sum(1 for _, tp, pl in ef if (lambda e: e is not None and getattr(e.packet, "from") == nums["O"])(decrypt_env(pl)[0]))
    note("3 opt-out", f"O's own packets on the broker (relayed by sharing nodes; NodeInfo/telemetry carry its OK-to-MQTT 0 bit): {o_own}")
    # ACL: efgw may not write a squad-named topic, msh/EFS or PKI (broker returns 135)
    rcs = {}
    for topic in (f"msh/EF/2/e/{squad_name}/!{nums['A']:08x}", f"msh/EFS/2/e/forest-chat/!{nums['G']:08x}", f"msh/EF/2/e/PKI/!{nums['A']:08x}"):
        info = phones.cl.publish(topic, b"\x00", qos=1)
        try:
            info.wait_for_publish(5)
        except Exception:
            pass
        rcs[topic.split("/")[4] + ("@EFS" if "/EFS/" in topic else "")] = info.rc
    for topic in ("msh/EFT/2/e/forest-chat/!ca5e9999", "msh/EF/2/e/forest-chat/" + gw_id, "msh/EFS/2/e/forest-chat/" + gw_id):
        phones.camp.publish(topic, b"\x00", qos=1)
    phones.cl.publish("msh/EFT/2/e/forest-chat/" + gw_id, b"\x00", qos=1)
    time.sleep(2)
    leaked_acl = [tp for _, tp, pl in obs if pl == b"\x00"]
    check("3 ACL", not leaked_acl, "efgw cannot write a squad, PKI, msh/EFS or msh/EFT topic; the camp login cannot write another "
          f"gateway's id, msh/EF or msh/EFS (observer saw {leaked_acl})")

    # ---- 4. ingest
    deadline = time.time() + 40
    while time.time() < deadline:
        st1 = json.loads((RUN / "internal" / "stats.json").read_text())
        if st1.get("new", 0) > stats0.get("new", 0) and os.path.getmtime(RUN / "internal" / "stats.json") > t_mesh + 2:
            break
        time.sleep(2)
    delta = {k: st1.get(k, 0) - stats0.get(k, 0) for k in set(st1) | set(stats0) if st1.get(k, 0) != stats0.get(k, 0)}
    check("4 ingest", delta.get("new", 0) > 0, f"ingest stored new packets from the mesh: {delta}")
    check("4 ingest", delta.get("dup", 0) > 0, "ingest removed duplicate gateway copies (several phones uplink the same packet)")
    bad_drops = {k: v for k, v in delta.items() if k.startswith("drop:") and k not in ("drop:not_ok_to_mqtt",)}
    check("4 ingest", not bad_drops, f"no decrypt/plaintext/root/rate drops: {bad_drops}")
    tok = secret("status.token")
    for n in ("A", "C", "G"):
        code, body = get(f"{STATUS}/node/{nums[n]}/status", tok)
        check("4 ingest", code == 200 and isinstance(json.loads(body), dict), f"status endpoint knows {n}: {code} {body!r}")
    code, body = get(f"{STATUS}/node/{nums['O']}/status", tok)
    check("4 ingest", code == 200 and json.loads(body) is None, f"status endpoint: O (opted out) never heard: {body!r}")
    db = sqlite3.connect(f"file:{RUN / 'ingest' / 'efmesh.db'}?mode=ro", uri=True)
    mx = db.execute("SELECT max(cell_bits) FROM nodes").fetchone()[0]
    check("4 ingest", mx == 19, f"finest cell ingest stores: {mx} bits (cells come from the trusted camp gateway G's copies)")
    code, body = get(STATUS + "/busy", tok)
    lv = {s["stage"]: s["level"] for s in json.loads(body)["stages"]} if code == 200 else {}
    note("4 busy", f"server busy.json: {lv} (5 opted-in nodes in Stage A, seen through the camp gateway; k_min and noise apply)")

    # ---- 5. sanitized root + Sonoran
    run(1)
    efs = [(t, tp, pl) for t, tp, pl in son if t >= t0]
    check("5 sanitized", efs and all(tp.startswith("msh/EFS/") for _, tp, _ in son),
          f"the sonoran login received {len(efs)} envelopes, all on msh/EFS ({len(son)} total)")
    real_ids = {f"!{v:08x}" for v in nums.values()}
    ports_seen, bits_seen, idleak, gws = set(), set(), [], set()
    for _, tp, pl in efs:
        env = mqtt_pb2.ServiceEnvelope.FromString(pl)
        p = env.packet
        gws.add(env.gateway_id)
        others = real_ids - {gw_id}
        if getattr(p, "from") in nums.values() or env.gateway_id in others or any(i in pl.decode("latin-1") for i in others):
            idleak.append(tp)
        ports_seen.add(p.decoded.portnum if p.WhichOneof("payload_variant") == "decoded" else "encrypted")
        if p.WhichOneof("payload_variant") == "decoded" and p.decoded.portnum == PORT_POS:
            bits_seen.add(pos_of(p.decoded.payload)[2])
        if any(m.encode() in pl for m in marks.values()):
            idleak.append("text " + tp)
    check("5 sanitized", ports_seen <= {PORT_POS, PORT_NODEINFO}, f"sanitized feed carries only POSITION/NODEINFO, decoded: {ports_seen}")
    check("5 sanitized", bits_seen and bits_seen <= {19}, f"sanitized positions: {bits_seen} bits")
    check("5 sanitized", not idleak, f"no real node id, gateway id or message text in the sanitized feed ({idleak[:3]})")
    check("5 sanitized", gws <= {PUB_GW, gw_id} and PUB_GW in gws, f"sanitized gateway ids: {gws} (every public gateway = 'pub'; "
          "the camp gateway keeps its id)")
    cells = {n: (coarsen_i(exact[n][0], 19) / 1e7, coarsen_i(exact[n][1], 19) / 1e7) for n in nums}
    want_map = {"A", "B", "C", "D", "E", "G"}
    deadline = time.time() + 90
    while True:
        code, body = get(SONORAN + "/api/map/nodes")
        m = json.loads(body) if code == 200 else {}
        feats = m if isinstance(m, list) else m.get("nodes", [])
        on = {}
        for f in feats:
            lat, lon = f.get("latitude", f.get("lat")), f.get("longitude", f.get("lon"))
            for n, (cl_, co) in cells.items():
                if lat is not None and abs(lat - cl_) < 1e-6 and abs(lon - co) < 1e-6:
                    on[n] = f
        if want_map <= set(on) or time.time() > deadline:
            break
        time.sleep(3)
    check("6 Sonoran", want_map <= set(on), f"Sonoran's map shows the mesh nodes at their 19-bit cell centres: {sorted(on)} "
          f"(want {sorted(want_map)}; {len(feats)} on the map)")
    check("6 Sonoran", "O" not in on, "the opted-out node is not on Sonoran's map")
    check("6 Sonoran", all(f.get("node_id") not in real_ids and f.get("precision_bits") == 19 for f in on.values()),
          f"map ids are pseudonyms, precision 19: {[(f.get('node_id'), f.get('precision_bits'), f.get('long_name')) for f in on.values()]}")
    if feats and not on:
        note("6 Sonoran", f"map feature keys: {sorted(feats[0])}")

    for cl in (obs_cl, son_cl, phones.cl, phones.camp):
        cl.loop_stop()
        cl.disconnect()
    for n in nodes.values():
        n.close()
    n_ok = sum(1 for _, ok, _ in results if ok)
    n_fail = sum(1 for _, ok, _ in results if ok is False)
    print(f"\n{n_ok} PASS, {n_fail} FAIL, {sum(1 for _, ok, _ in results if ok is None)} NOTE")
    if args.json:
        Path(args.json).write_text(json.dumps({"results": [{"link": l, "ok": o, "msg": m} for l, o, m in results],
                                               "uplinks": len(phones.sent), "reencrypted": phones.reencrypted,
                                               "air": air.delivered}, indent=1))
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
