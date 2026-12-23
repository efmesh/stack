#!/usr/bin/env python3
"""Short load burst through the local broker: N unique packets x 3 gateway copies from 30 public gateways,
published as fast as the broker takes them (QoS 1). Measures how long Sonoran's ingest and efmesh-ingest
take to catch up. Numbers feed README "Resources". Local only; nice'd; a few seconds of CPU.

    .venv/bin/python scripts/loadtest.py [unique_packets=2000]
"""
from __future__ import annotations

import json
import random
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
RUN = STACK / ".run"
sys.path.insert(0, str(STACK.parent / "efmesh-ingest"))
import paho.mqtt.client as mqtt  # noqa: E402

from tests import synth  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
GWS = [f"!1d{n:06x}" for n in range(1, 31)]


def sql(q: str) -> int:
    return int(subprocess.run(["docker", "exec", "efmesh-timescaledb-1", "psql", "-U", "postgres", "-d", "azmsh",
                               "-Atc", q], capture_output=True, text=True, check=True).stdout.strip())


def main() -> int:
    rnd = random.Random(7)
    pid0 = (int(time.time()) % 100_000) * 10_000 + 5_000_000_000 % 1_000_000
    per_gw: dict[str, list] = {g: [] for g in GWS}
    for i in range(N):
        node = 0x1D000000 + rnd.randint(1, 1200)
        lat, lon = 43.69 + rnd.random() * 0.02, -86.38 + rnd.random() * 0.05
        data = synth.data_position(lat, lon, 19) if i % 3 == 0 else synth.data_telemetry()
        ch = "forest-chat" if i % 3 == 0 else "MediumFast"
        pkt = synth.encrypted_packet(ch, node, pid0 + i, data)
        for g in rnd.sample(GWS, 3):
            per_gw[g].append(synth.envelope(ch, g, pkt))
    total = sum(len(v) for v in per_gw.values())
    seen0 = sql("SELECT count(*) FROM packet_seen")
    st0 = json.loads((RUN / "internal" / "stats.json").read_text())
    pw = (RUN / "secrets" / "efgw.pw").read_text().strip()
    done = threading.Barrier(len(GWS) + 1)

    def run(g: str) -> None:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"load-{g}", protocol=mqtt.MQTTv5)
        c.tls_set_context(ssl.create_default_context(cafile=str(RUN / "certs" / "ca.crt")))
        c.username_pw_set("efgw", pw)
        c.max_inflight_messages_set(50)
        c.connect("127.0.0.1", 18883, 30)
        c.loop_start()
        infos = [c.publish(t, p, qos=1) for t, p in per_gw[g]]
        for inf in infos:
            inf.wait_for_publish(120)
        c.disconnect()
        c.loop_stop()
        done.wait()

    t0 = time.time()
    for g in GWS:
        threading.Thread(target=run, args=(g,), daemon=True).start()
    done.wait()
    t_pub = time.time() - t0
    while time.time() - t0 < 300:
        if sql("SELECT count(*) FROM packet_seen") - seen0 >= total:
            break
        time.sleep(1)
    t_son = time.time() - t0
    son = sql("SELECT count(*) FROM packet_seen") - seen0
    time.sleep(12)   # efmesh-ingest writes stats every 10 s
    st = json.loads((RUN / "internal" / "stats.json").read_text())
    d = {k: st.get(k, 0) - st0.get(k, 0) for k in st}
    print(json.dumps({"unique": N, "envelopes": total, "publish_s": round(t_pub, 1),
                      "publish_rate_per_s": round(total / t_pub), "sonoran_rows": son,
                      "sonoran_caught_up_s": round(t_son, 1), "sonoran_rate_per_s": round(son / t_son),
                      "efmesh_ingest_delta": {k: v for k, v in d.items() if v}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
