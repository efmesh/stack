# efmesh-stack: the EF Mesh 2027 server, as one stack

Part of EF Mesh; overview of all repos, yearly steps and privacy rules: `docs/HANDOVER.md` in efmesh-deploy.
License: GPL-3.0-or-later (`LICENSE`). Copyright (C) 2026 EF Mesh contributors. Sonoran is not part of this repo: it is the Sonoran maintainers' project
(github.com/ArizonaMeshtasticCommunity/sonoran), run unmodified from the pinned release in `vendor/sonoran.REF`.
Needs Docker and the efmesh-ingest venv (`../efmesh-ingest/.venv`). Tests without Docker:
`../efmesh-ingest/.venv/bin/python -m pytest -q tests`.

Broker, 443 router, site placeholder, efmesh-ingest and a private Sonoran, wired together the way the
festival server will run them. Local only: nothing here is pushed, deployed or published. The deploy kit
(`~/code/efmesh-deploy`, docs/STACK-CONTRACT.md) installs this repo on the server.

```
gateways (efgw, 8883) ─┐                             ┌─> efmesh-ingest ── busy.json (internal) ─> bot (host, DM only)
                       │                             │      ├─ heat.json (own volume) ─> organiser nginx 127.0.0.1:8090 ─> Access
camps (camp-*, 8884) ──┼─> mosquitto (ACL, TLS) ─────┤      ├─ status endpoint 127.0.0.1:8787 (token)
camps via 443 (SNI) ───┘   ^ haproxy :443 ─> site    │      └─ sanitized feed ─> msh/EFS (only ingest writes)
                                    msh/EFS only ────┴─> Sonoran ingest (`sonoran` login reads ONLY msh/EFS)
                                                          ─> TimescaleDB <─ sonoran_cleanup.py (24 h, fail closed)
                                                          ─> Sonoran web 127.0.0.1:8000 ─> Cloudflare Tunnel + Access
```

## Layout

| Path | What |
|---|---|
| `compose.yml` | production model: `broker`, `router`, `site`, `efmesh-ingest`, `organiser` (profile), plus Sonoran by `include:` |
| `vendor/sonoran/` | Sonoran **v2026.12.07** (`a007c60d`), exported byte for byte from `~/code/sonoran` by `scripts/fetch-sonoran.sh` (gitignored; ref in `vendor/sonoran.REF`). Never modified, never a beta-sonoran directory. |
| `config/sonoran/override.yml` | config-only override of Sonoran's own compose: our env file, memory limits, broker network, TimescaleDB telemetry off, `mesh-graph` and `backup` off, Sonoran ingest behind a profile |
| `config/sonoran/sonoran.env.in` | every Sonoran setting we use (privacy settings marked) |
| `scripts/sonoran_cleanup.py` | Sonoran DB cleanup on our side: nothing older than 24 h, no node unheard for 24 h; fails closed (stamp) |
| `tests/` | unit tests for the cleanup and the organiser page extract (`../efmesh-ingest/.venv/bin/python -m pytest -q tests`) |
| `config/broker/acl.test` | local test logins only (`observer`, `rogue`, test camp ids) |
| `compose.local.yml` | this Mac: loopback ports, small limits, cached TimescaleDB image |
| `scripts/init.py` | certs, random logins, rendered broker config, Sonoran env (idempotent; see below) |
| `chain/` | `make chain`: the end-to-end test with EF firmware sim nodes set up by efmesh-setup (chain/README.md) |
| `scripts/` | `up.sh`, `down.sh`, `native.sh`, `seed.py`, `verify.py`, `loadtest.py`, `screenshots.mjs`, `logs.sh` |
| `screenshots/` | Sonoran with the seeded festival (headless Chromium) |

The broker config is efmesh-broker's, unchanged (`mosquitto.conf`, `haproxy.cfg`, site placeholder), and so is
its ACL: `efmesh-broker/config/acl` is the single source of every rule, including `ingest`'s write on `msh/EFS`
and the read-only `sonoran` login. `scripts/init.py` only appends the deployment's camp blocks (`acl.camps`) and,
locally, `config/broker/acl.test`. The stack keeps no ACL lines of its own.

### Broker repo changes (adopted in efmesh-broker `ec1f684`, 12-22)

The stack used to carry these as an overlay (`config/broker/acl.stack`); efmesh-broker now has them, so the overlay
is gone.

1. **`user ingest`: write on the sanitized root**: `topic write msh/EFS/2/e/{MediumFast,forest-chat,Weather}/+`,
   in its one block next to its reads.
2. **`user sonoran`, read only, ONLY the sanitized root**: `topic read msh/EFS/2/e/{MediumFast,forest-chat,Weather}/+`.
   No raw `msh/EF` or `msh/EFT`, no write, no PKI, no squad, no map or json. Its line goes in `config/passwd`
   (port 8883, like `ingest`).
3. **Nobody else writes `msh/EFS`**: `efgw` (`msh/EF/...`) and camp logins (`msh/EFT/...`) can't; keep it
   that way (no `msh/#` or `msh/+/...` write patterns). efmesh-broker `test/acl_test.sh` covers it: efgw and
   a camp refused on `msh/EFS/2/e/MediumFast/!00707562` (135), ingest allowed, sonoran refused on `msh/EF/...` and
   on any write, sonoran receives `msh/EFS` (positive control). efmesh-stack `make verify` section 3 does exactly
   this live.
4. **Camp blocks are deployment data, not template**: the example camp block is out of `config/acl`; the test camp
   login lives in `config/broker/acl.test` here.

## Commands (local)

```
make up            # containers (load-gated, one at a time, memory-limited) + native apps
make seed          # synthetic festival traffic through the broker (efmesh-ingest/tests/synth.py)
make verify        # PASS/FAIL checks: ingest, Sonoran map, ACL, busy file, Sonoran privacy, 24 h cleanup,
                   #   organiser heat export (section 7; heat.json first appears up to 30 min after ingest starts)
make chain         # the whole chain with real EF firmware: setup -> mesh -> squad -> phone uplink -> broker ->
                   #   ingest -> msh/EFS -> Sonoran, plus the negative checks (chain/README.md; ~5 min)
make screenshots   # headless Sonoran -> screenshots/ (Playwright loaded as a library from PLAYWRIGHT_LIB,
                   #   default $HOME/code/bnb-site/node_modules/playwright: set it to any installed playwright package)
make logs          # containers + native logs
make status
make down          # stop natives, remove containers + network (data volumes kept)
make down-volumes  # ... and delete all stored data
make config        # validate the production compose model with every profile, and the local merge (no containers)
```

**Local** (this Mac): the Colima VM has about 1 GB, shared, so only `broker`, `router`, `site`, `organiser` and
`timescaledb` run in Docker (48 + 32 + 16 + 16 + 320 = 432 MB limits). efmesh-ingest and Sonoran's migrate, ingest,
web and jobs run natively (`scripts/native.sh`, logs in `.run/logs/`, all on 127.0.0.1):
efmesh-ingest from `../efmesh-ingest/.venv`, Sonoran from `.venv-sonoran` (`uv sync --frozen` from the
release's lockfile into this repo; uv's user-level Python 3.13; no system installs). Ports: broker
127.0.0.1:18883/18884, router 127.0.0.1:10443, TimescaleDB 127.0.0.1:15432, Sonoran 127.0.0.1:18000,
status endpoint 127.0.0.1:18787. Restarting `broker` needs `router` and `site` recreated (they share its
network namespace): `dc up -d --no-deps --force-recreate site router`.

Local deviations from production, all deliberate:
- TimescaleDB is the cached `timescale/timescaledb-ha:pg17` image (built 12-03), not upstream's digest pin:
  that is a 4 GB pull, so it was left for later. Pull the pin off-peak before trusting a load test.
- Native Sonoran jobs run with `JOBS_ISOLATE=false` (its supervisor measures memory through `/proc`, Linux
  only). Containers keep isolation.
- Native Sonoran trusts the local test CA through `SSL_CERT_FILE` (Sonoran has no CA setting; it uses
  `ssl.create_default_context()`). Production uses the real ACME certificate and needs nothing.
- The organiser container has no network at all (`network_mode: none`; verify asks it with `docker exec`), mounts
  the native ingest's `.run/internal/organiser` (bind, read-only) and runs as this Mac's uid/gid (virtiofs shows
  macOS owners). Its page is `.run/organiser-site`, efmesh-pages `site/organiser/` at HEAD without `data/`, written
  by `init.py --mode local`.
- The DB cleanup runs natively every 10 min (`sonoran-cleanup` in `scripts/native.sh`, after one run at start);
  production runs it from `efmesh-sonoran-cleanup.timer` every 30 min (efmesh-deploy).

## Production (server)

```
python3 scripts/init.py --mode prod          # once; efmesh-deploy runs it with .run -> /etc/efmesh/secrets
FESTIVAL_END=2027-06-27 docker compose up -d                       # no Sonoran ingest
FESTIVAL_END=2027-06-27 docker compose --profile sonoran-ingest up -d   # Sonoran on the sanitized feed (option c);
                                                                        # needs efmesh-sonoran-cleanup.timer
```

- `FESTIVAL_END` has **no default**: compose refuses to start without it (EF's last day is June 27).
- `init.py` is idempotent and never loses a login: existing `passwd` lines (and hashes) are kept and only
  missing stack logins are added; prod mode writes **no example camp**; `passwd-camp` is created empty once
  and never rewritten; real camp ACL blocks live in `.run/broker/acl.camps` (created once, never rewritten;
  camp blocks found in an existing `acl` are moved there before `acl` is re-rendered). Prod files are 0600,
  owned by the mosquitto uid (1883) when run as root; key files 0600. Placeholder self-signed certs are made
  only if none exist (efmesh-deploy installs the ACME ones).
- Ports: 8883, 8884 and 443 published on the broker (nftables from efmesh-broker in front); 8885 and 8443 stay
  inside the broker's namespace; Sonoran web on 127.0.0.1:8000 only; efmesh-ingest on the host network so its
  status endpoint stays on host loopback for the bot (`--status-host 127.0.0.1`).
- efmesh-ingest verifies the broker against the system CA bundle (`INGEST_CAFILE` overrides it, e.g. to pin
  ISRG Root X1 like the firmware).
- **The bot** (`~/code/efmesh-setup/bot/run.js`) is a host process, not a container: it needs the USB node
  and must reach the status endpoint on loopback. `node bot/run.js --config /etc/efmesh/bot.json` with
  `statusUrl: http://127.0.0.1:8787`, `statusTokenFile` = `.run/secrets/status.token`, `serialDevice`, the
  bot node number and a `killFile`; run it under systemd (`Restart=on-failure`). It answers DMs only.
- **Organiser page** (org.efmesh.com, efmesh-deploy docs/ORGANISER.md): `--profile organiser`, only once its
  Access app exists. nginx-unprivileged (tag + digest pinned, `ORGANISER_IMAGE`), read-only root, uid 10002 in
  group 10001, all capabilities dropped, 16 MB, host network on 127.0.0.1:8090, config = efmesh-deploy
  `config/organiser-nginx.conf` (heat.html + `/data/heat.json`; every other `/data/` path 404). efmesh-ingest
  writes `--heat-json` (0640) into its own volume `organiser_export` (mounted over
  `/var/lib/efmesh/internal/organiser`; the image creates that directory 0750 10001:10001 so Docker seeds the
  volume with that owner); the organiser mounts **only** that volume, read-only. `ingest_data` (DB, busy.json,
  stats.json) is never mounted into it.
- Sonoran's web has no login. It is only reachable through Cloudflare Tunnel + Access (owner only); it binds
  127.0.0.1. Sonoran's ingest and jobs still run with sections hidden, so Access is the real control.

## Verification (12-22, local; full output `docs/verify-2026-12-22.txt`)

`make seed`: 93 public nodes at three fake stages (70/20/3), 3 opted-out nodes, 1 stock node with an exact
position on the public primary; NodeInfo with real-looking names, 19-bit forest-chat positions, device
telemetry, some text. 306 unique packets, 915 envelopes through efgw on 8883, camps on 8884 and one camp through
haproxy on 443 (SNI, cert verified). `make verify`: **0 FAIL, 0 GAP** (46 PASS) with Sonoran on the sanitized
feed (it was 7 GAP with Sonoran on the raw topics):

- **ingest counts it**: 303 stored, 606 duplicates removed, 6 opted-out envelopes dropped, no other drops;
  finest stored cell 19 bits; busy levels A Busy / B Normal / C Quiet (under k); bot `check` answers for a
  seeded node and `null` for an opted-out one.
- **Sonoran still maps the mesh**: `/api/map/nodes` places 94 nodes, all `precision_bits` 19, every coordinate a
  19-bit cell centre, every id a `!xxxxxxxx` pseudonym, names = its last 4 hex digits; gateways = the camp ids
  plus `!00707562` ("pub"). See `screenshots/03b-map-zoomed.png` (dots, no links) and `02-nodes.png`.
- **topics**: the `sonoran` login subscribed to `msh/#` gets nothing but `msh/EFS`; a control position on
  `msh/EF` reaches it only as ingest's sanitized copy; efgw, a camp and sonoran are refused (135) on `msh/EFS`;
  every upload topic in Sonoran's DB is `msh/EFS`.
- **Sonoran's DB holds**: no real node or public-gateway id (103 checked) in any id column, topic, payload or
  raw packet; no names, hardware model or public key; no text and no ciphertext (0 text, 0 opaque, 0 of 188
  raw packets encrypted); ports 3 and 4 only, 0 telemetry/neighbour/traceroute rows; nothing finer than 19
  bits; no opted-out node (95 positioned = the 95 opted-in); none of the published channel keys.
- **cleanup**: with rows planted 26 h back (and an aged node) it exits 0, refreshes the stamp, leaves nothing
  older than 24 h in 18 hypertables, 4 aggregates or `node.last_heard`, and keeps all 99 live nodes; an
  unclassified table makes it exit 2 without touching the stamp; a 3-hour-old stamp stops the feed
  (`sanitize:drop:cleanup_stale`), and a clean run resumes it.
- **busy file internal**: unchanged (0640 in 0750, refused as web root, no container sees it, status
  endpoint 127.0.0.1 only with token).

## Sonoran: sanitized feed (P6 option c, owner 12-22)

Sonoran runs unmodified and reads ONLY `msh/EFS`. efmesh-ingest (`--sanitize-root EFS`, `sanitize.py`) republishes
each packet it accepted, rebuilt from an allowlist (details and tests: efmesh-ingest README "Sanitized feed"):

| Rule | Enforced by | What Sonoran gets |
|---|---|---|
| ports | sanitizer | POSITION and NODEINFO only; no text, telemetry, neighbour info, traceroute, routing, waypoints, paxcounter, range test |
| no text, no ciphertext | sanitizer + config | packets re-encoded **decoded**; Sonoran's `CHANNEL_KEYS` is one random key no channel uses, so nothing encrypted is readable |
| 19-bit cap | sanitizer | lat/lon/precision only, always re-truncated to <= 19 bits (~90 x 65 m) |
| node ids | sanitizer | daily HMAC pseudonym as a normal `!xxxxxxxx` (own key, memory only, 06:00 EF rotation, not joinable to ingest's); packet ids re-mapped too |
| names | sanitizer | `long_name` = `short_name` = the pseudonym's last 4 hex digits; plus role. No hardware model or public key |
| opt-out | ingest + sanitizer | OK-to-MQTT bit required (sticky for the day); deletion requests dropped |
| gateways | sanitizer | every public gateway = `!00707562` ("pub"); camp gateways keep their id; RSSI/SNR/hops kept |
| topics | broker ACL | `sonoran` reads only `msh/EFS`; only `ingest` writes it |
| retention | Sonoran config + `sonoran_cleanup.py` | `RETENTION_DAYS_*=1` (minimum) and the cleanup: nothing older than 24 h, no node unheard for 24 h |
| fail closed | cleanup + ingest | the stamp is touched only after a fully clean run; ingest forwards nothing while it is over 2 h old |

**The cleanup** (`scripts/sonoran_cleanup.py`; `--print-sql` shows every statement). psql inside the TimescaleDB
container as `postgres`: (1) introspects every table, matview and continuous aggregate in `public`; (2) in one
transaction deletes, per a MANIFEST that classifies all 50 tables of v2026.12.07 (incl. alembic_version), node-keyed rows of nodes not
heard in 24 h, those `node` rows, every row older than 24 h by its time column, and the gaps-siting tables (off);
(3) refreshes the 4 hourly aggregates up to the cutoff hour (they can't be DELETEd); (4) counts what is left.
Exit 0 + stamp only if nothing is left AND every table is classified AND every MANIFEST table exists; 1 on SQL
error or leftovers, 2 on schema drift (old rows are still deleted). Unit tests: `tests/test_sonoran_cleanup.py`.

**What the Sonoran map can show now**: a dot per opted-in node at its 19-bit cell, under a daily pseudonym and
4-hex-digit name; node role; per-gateway signal and hops for our camp gateways and one pooled "pub" gateway;
packets per channel per hour; up to 24 h. **What it cannot show**: real node ids or names, text (not even
ciphertext), battery/device/environment telemetry, neighbour links (its links layer is empty: Sonoran draws
links only from NeighborInfo, which "who can hear whom" rules out), traceroutes, exact positions, opted-out
nodes, anything older than 24 h, or a node across days by name.

**Residual gaps**: up to 24 h of 19-bit cells per daily pseudonym (Sonoran's position table and
`/api/map/track`, behind Access); a stationary node is in the same cell every day, so its pseudonyms link by
place; positions forged on the public root (published keys) can reach the map; a pseudonym changes at 06:00, so
a node shows twice on the map until the old one ages out (24 h); Sonoran's `node` rows for camp gateways carry
their real (ours) ids. The site wording for the organizer map is drafted in efmesh-site `draft/ef27` `mqtt.md`.

## Resources

Measured locally (12-22, seeded festival of ~100 nodes; macOS footprint / Docker usage):

| Service | Memory | Note |
|---|---|---|
| mosquitto | 4-7 MB | 0.1 % CPU |
| haproxy / nginx site | 15 / 5 MB | idle |
| TimescaleDB | 94-97 MB (limit 320 MB, shared_buffers 48 MB) | DB 16 MB after ~7k uploads; 13 % CPU during the burst |
| efmesh-ingest | 37-40 MB | its own load test: 600 k envelopes in 7.8 s |
| Sonoran ingest / web / jobs | 64-66 / 89-100 / 83-92 MB | jobs runs without coverage/gaps |

Load burst (`scripts/loadtest.py 2000`): 6,000 envelopes (2,000 unique x 3 gateway copies, 30 gateways)
published in 1.1 s; **Sonoran's ingest kept up at about 54 envelopes/s** and took 111 s to store all 6,000
(native, `nice`, database capped at 320 MB and 1 CPU, on a Mac at load 9-13). efmesh-ingest is not the limit.

Festival load (efmesh-sim, 1,200 nodes, 30 camp gateways, 4 days): trusted gateways deliver about 15-16
envelopes/s on average (5.69 M copies), bursts to about 250/s for a few seconds; phone gateways add up to 3
copies per packet. **Estimate: 35-50 envelopes/s mean, 250-300/s bursts, about 3-4 M uploads a day.** Sonoran's
measured 54/s covers the mean; bursts queue and drain in seconds to minutes. Sonoran stores each upload as a
`packet_seen` row: about 1 GB a day of database at 1-day retention (chunks drop whole, so plan for a few days).

**Server (production):**

| | With Sonoran ingest (option c) | Sonoran ingest off (a) |
|---|---|---|
| vCPU | 2 (Sonoran ingest is single-process and DB-bound) | 1 |
| RAM | 4 GB: TimescaleDB 1 GB, Sonoran web 512 MB, ingest 384 MB, jobs 512 MB, efmesh-ingest 256 MB, broker 256 MB, router/site 96 MB, organiser 16 MB, OS + Docker ~1 GB | 2 GB |
| Disk | 50 GB SSD: images ~6 GB (TimescaleDB image 4 GB), DB 5-10 GB at 1-day retention, logs capped (Docker json-file 10-20 MB x 3 per service), ingest DB < 1 GB | 25 GB |
| Network | ~3-5 KB/s mean in, < 100 KB/s bursts; 300 TLS connections | same |

**Size profiles.** Every memory cap above, the TimescaleDB settings (`TSDB_SHARED_BUFFERS`, `TSDB_WORK_MEM`,
`TSDB_MAX_CONNECTIONS` and the rest in `config/sonoran/override.yml`), Sonoran's `SONORAN_WEB_WORKERS` and
`SONORAN_JOBS_MEMORY_LIMITS`, and efmesh-ingest's `INGEST_BATCH_SIZE` are compose variables. Their defaults
here keep the behaviour above. Production sets them per box size (off-season 4 GB or 2 GB, festival 8 GB) in
efmesh-deploy `config/size/*.env`. Privacy settings are not size variables.

Not measured here: the pinned TimescaleDB image, Sonoran in containers, a sustained (hours-long) load, 300
real gateway connections, and the `efmesh-ingest` container image (defined in `compose.yml`, not built on this
Mac to spare the shared VM).
