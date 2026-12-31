# chain: the whole EF Mesh chain in one local test

```
make chain        # = sh chain/run.sh ; exit 0 only if every check passes
```

One run takes about 5 minutes. It starts the local stack if it isn't up (`make up`, and `make down` afterwards),
takes the shared sim lock (`/private/tmp/efmesh-sim.lock`), runs seven EF nodes, and stops everything it
started. Results: `.run/chain/chain.log` (one PASS/FAIL/NOTE line per check), `.run/chain/chain.json`, node logs
in `.run/chain/logs/`. `sh chain/run.sh --keep-stack` leaves a stack it started running.

Needs: the local stack's prerequisites (README "Commands"), the EF firmware's macOS build
(`efmesh-firmware` branch `ef27`, `pio run -e native-macos`, or set `EF_MESHTASTICD`), and the `efmesh-setup`,
`efmesh-app` and `efmesh-ingest` checkouts next to this repo. Nothing in those repos is changed.

## What runs

| Step | What | Real code |
|---|---|---|
| nodes | 7 meshtasticd nodes, simulated radio (no RF), no UDP, loopback only (`sandbox-exec` with efmesh-app `sim/ef/loopback.sb`) | efmesh-firmware ef27, unchanged |
| setup | each node gets the one-click EF setup over its TCP API: A makes a squad, B joins from A's invite link, C D E G no squad, O ticks "don't share"; G then gets the camp root `msh/EFT` | efmesh-setup `planEfSetup`, `check`, `squadsFromLink`, `NodeClient` (`chain/setup.mjs`) |
| air | `chain/chain.py` carries each node's transmissions to its radio neighbours: the stage crowd A B C D E O hear each other, the camp gateway G hears only E | SimRadio frames; see below |
| phones | every node's "MQTT via phone" handover is published with the shared `efgw` login (TLS, port 18883), through the app's uplink gates; G's goes out on its camp login (port 18884) | the gates of efmesh-app `spec/PROTOCOL.md` "Uplink gates" |
| server | broker ACL + TLS, efmesh-ingest (dedupe, decrypt, coarsen, busy), sanitized root `msh/EFS`, Sonoran | this stack, unchanged |

**The air.** SimRadio hands every packet a node transmits to its API, already decoded, with the sender's channel
index. A packet on a channel the receiver also has (same name and key) is delivered on the receiver's own index
for it; on a channel it lacks, the script encrypts it with the sender's channel key and delivers ciphertext, as
LoRa would. Without that, a node with a different channel list would "hear" a squad it has no key for.

**Sim corrections, counted in the log.** A packet a node relays reaches its phone handover as plaintext (SimRadio
delivered it decoded); on air it would be ciphertext, so the phone step encrypts those with the public channel's
key before the gates. The nodes run without meshtasticd's `-s` flag (that flag also turns PKI off), with
`Lora: Module: sim` from efmesh-app `sim/ef/node.yaml`. Each node's boot NodeInfo goes out before the air runs,
so the script waits out the 60 s throttle and asks each node for one (heartbeat nonce 1).

**The camp gateway.** A node's id is derived from its fresh public key, so it can't be in `config/broker/acl.test`.
For the run, `chain.py` adds the documented camp block (3 topic lines for G's id) for the test login
`camp-sherwood` to `.run/broker/acl`, sends the broker SIGHUP, and puts the file back (and SIGHUP) at the end.

## What it checks

1. **setup**: efmesh-setup's own checker finds nothing red after its own plan; MediumFast, 3 hops, the channel
   layout (blank primary, squad exact, forest-chat 19 bits, Weather), uplink only on the public channels, MQTT
   via phone, encryption on, JSON off; O fully opted out; B's squad equals A's.
2. **mesh**: squad mates get each other's exact position and messages on the squad channel; no one else sees
   them; the DM arrives PKI-encrypted and only at B; 19-bit forest-chat positions from everyone who shares reach
   other phones, including G through E's relay (what the phones' busy estimate uses); nothing from O; no
   position on the public primary.
3. **uplink / broker**: every sharing node uplinks, O hands over nothing, the firmware never hands over the
   squad; everything on `msh/EF` is ciphertext, positions <= 19 bits, no exact coordinate bytes, no squad, no DM
   text; forest-chat text arrives (positive control); ACL refusals for efgw (squad, PKI, msh/EFS, msh/EFT) and
   the camp login (another gateway's id, msh/EF, msh/EFS).
4. **ingest**: new packets stored, duplicate copies removed, no decrypt/plaintext drops, the status endpoint
   knows A C G and not O, cells at most 19 bits (from the camp gateway); server busy level noted.
5. **sanitized root**: the `sonoran` login receives only `msh/EFS`, only POSITION/NODEINFO, decoded, 19 bits,
   no real node id or text, public gateways as `!00707562`.
6. **Sonoran**: its map shows A B C D E G at their 19-bit cell centres under pseudonyms; O is absent.

NOTE lines are measurements, not checks (air deliveries, re-encrypted relays, the stock-app DM on slot 0, the
server busy level). The busy bot (efmesh-setup `bot/`) is on hold and not part of the run.
