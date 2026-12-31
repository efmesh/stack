#!/usr/bin/env node
// SPDX-License-Identifier: GPL-3.0-or-later
// Apply the EF setup to one simulated node, with efmesh-setup's own rules (planEfSetup + check), over the
// node's TCP API on loopback instead of USB serial. Nothing in efmesh-setup is changed or copied: its modules
// are imported from the checkout next to this repo (EFMESH_SETUP_DIR).
//
//   node chain/setup.mjs --port 4441 [--new-squad <name>] [--invite <meshtastic.org/e/ URL>] [--no-share]
//
// Prints one JSON line: { num, firmware, invite?, before, after, layout, gateway, channels }.
//   --new-squad  makes a squad the way the setup page does (generateSquadKey) and prints its invite link
//   --invite     joins a friend's squad from their link (squadsFromLink, the "paste or scan" path)
//   --root       then set this MQTT root (a camp gateway: msh/EFT)
//   --no-share   the page's "don't share" box: OK to MQTT off, no uplink, MQTT and the phone proxy off
import net from "node:net";
import path from "node:path";
import { pathToFileURL } from "node:url";

const setupDir = process.env.EFMESH_SETUP_DIR ?? path.resolve(import.meta.dirname, "../../efmesh-setup");
const mod = (p) => import(pathToFileURL(path.join(setupDir, p)).href);
const { NodeClient, planWrites } = await mod("src/client.js");
const { planEfSetup } = await mod("src/profile.js");
const { check } = await mod("src/checker.js");
const { generateSquadKey, buildInviteUrl, squadsFromLink } = await mod("src/squad.js");

const args = process.argv.slice(2);
const arg = (k) => { const i = args.indexOf(k); return i >= 0 ? args[i + 1] : undefined; };
const port = Number(arg("--port"));
const sharing = !args.includes("--no-share");

function connect() {
  return new Promise((resolve, reject) => {
    const sock = net.createConnection({ host: "127.0.0.1", port }, () => {
      let cb = () => {};
      sock.on("data", (d) => cb(Uint8Array.from(d)));
      const transport = { write: (b) => new Promise((r) => sock.write(b, r)), onData: (f) => (cb = f) };
      resolve({ sock, client: new NodeClient(transport) });
    });
    sock.on("error", reject);
  });
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function snapshot() {
  for (let i = 0; i < 40; i++) {
    try {
      const c = await connect();
      const snap = await c.client.readSnapshot({ timeoutMs: 20000 });
      return { ...c, snap };
    } catch { await sleep(500); }
  }
  throw new Error(`port ${port}: no snapshot`);
}
const findings = (snap) => check(snap, { sharingOptIn: sharing }).map((f) => ({ sev: f.sev, id: f.id }));

let squad = null, invite;
if (arg("--new-squad")) {
  squad = { name: arg("--new-squad"), keyBytes: generateSquadKey().bytes };
  invite = buildInviteUrl(squad);
} else if (arg("--invite")) {
  const r = squadsFromLink(arg("--invite"));
  if (!r.ok || !r.squads.length) throw new Error(`invite not accepted: ${r.errors}`);
  squad = r.squads[0];
}

const first = await snapshot();
const before = findings(first.snap);
const plan = planEfSetup(first.snap, { squad, sharing });
await first.client.applyWrites(plan.writes, first.snap.myNodeNum);
await sleep(1500);            // commitEditSettings: the node saves and reboots (re-exec, same port)
first.sock.destroy();
await sleep(3000);
let second = await snapshot();
if (arg("--root")) {
  // A camp gateway (efmesh-deploy docs/SECRETS.md): the EF setup, then the camp's own root msh/EFT.
  await second.client.applyWrites(planWrites(second.snap, [{ mqtt: { root: arg("--root") } }]), second.snap.myNodeNum);
  await sleep(1500);
  second.sock.destroy();
  await sleep(3000);
  second = await snapshot();
}
const after = findings(second.snap);
second.sock.destroy();
const s = second.snap;
console.log(JSON.stringify({
  num: s.myNodeNum, firmware: s.firmwareVersion, invite, before, after, layout: plan.layout, gateway: plan.gateway,
  okToMqtt: s.lora?.configOkToMqtt, mqtt: { enabled: s.mqtt?.enabled, proxy: s.mqtt?.proxyToClientEnabled, root: s.mqtt?.root,
    encryption: s.mqtt?.encryptionEnabled, json: s.mqtt?.jsonEnabled, tls: s.mqtt?.tlsEnabled },
  preset: s.lora?.modemPreset, hopLimit: s.lora?.hopLimit,
  channels: s.channels.filter((c) => c && c.role !== 0).map((c) => ({ i: c.index, name: c.settings?.name, psk: Buffer.from(c.settings?.psk ?? []).toString("base64"),
    prec: c.settings?.moduleSettings?.positionPrecision ?? 0, up: Boolean(c.settings?.uplinkEnabled) })),
}));
process.exit(0);
