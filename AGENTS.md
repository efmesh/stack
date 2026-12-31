# AGENTS.md: efmesh-stack (the whole EF Mesh server, as one Compose model)

For people and AI agents. Contributing rules for every EF Mesh repo: `CONTRIBUTING.md` in the `efmesh/.github`
repo. Overview of all repos: `docs/HANDOVER.md` in efmesh-deploy.

## What this repo is

The festival server wired together: mosquitto + haproxy with efmesh-broker's config (unchanged), the 443
router, a placeholder site, efmesh-ingest, the organiser pages (profile, off by default) and a private Sonoran
map. `compose.yml` is the production model; `compose.local.yml` runs it on one machine with loopback ports and
small memory caps. `chain/` is the end-to-end test from radio setup to Sonoran.

## How it fits

`efmesh-deploy` installs this repo on the VPS (`docs/STACK-CONTRACT.md` there). Sonoran is its maintainers'
project, run **unmodified**: `scripts/fetch-sonoran.sh` exports the release pinned in `vendor/sonoran.REF`
into the git-ignored `vendor/sonoran/`; EF Mesh changes only `config/sonoran/`. Check out efmesh-broker,
efmesh-ingest (with its `.venv`), efmesh-setup, efmesh-app and efmesh-firmware next to this repo.

## Commands

```sh
../efmesh-ingest/.venv/bin/python -m pytest -q tests   # verified 2026-12-30: 17 passed (no Docker)
make config        # verified 2026-12-30: "compose OK" (validates every profile, starts nothing)
make up            # containers (load-gated, memory-limited) + native apps
make seed          # synthetic festival traffic through the broker
make verify        # PASS/FAIL: ingest, Sonoran map and precision, ACL, no squad/PKI, busy file internal, cleanup
make chain         # 7 simulated EF nodes set up by efmesh-setup -> squad -> phone uplink -> broker -> ingest -> Sonoran
make down          # stop; data volumes kept (make down-volumes deletes them)
```

`make up seed verify` and `make chain` were not rerun for this file; the last `make chain` run (65 PASS, 0
FAIL) is `docs/chain-2026-12-30.txt`. `make chain` needs the EF firmware's native build (`EF_MESHTASTICD`,
chain/README.md) and takes the shared sim lock; its nodes use a simulated radio on loopback, no RF.

## Rules that must not break

- Never modify Sonoran's code or vendor it into git; config only, from its own repo, pinned by release.
- The broker ACL comes from efmesh-broker unchanged; `scripts/init.py` only appends deployment camp blocks
  and, locally, the test logins in `config/broker/acl.test`. No ACL lines of its own here.
- Sonoran sees only `msh/EFS` (the sanitized feed) and keeps 24 h (`scripts/sonoran_cleanup.py`, fails
  closed). TimescaleDB telemetry, mesh-graph and Sonoran's own backup stay off (`config/sonoran/override.yml`).
- Busy and heat files stay internal; the organiser profile only behind Access in production.
- `FESTIVAL_END` has no default on purpose: ingest must not start without it.
- Local runs: loopback ports only, memory-capped containers, no external brokers, no real radios.
- No credentials in git: `scripts/init.py` makes random local logins and certificates.

## Where to start reading

1. `README.md` (diagram, layout, commands), `compose.yml`, `compose.local.yml`.
2. `chain/README.md` (what the end-to-end test proves), `scripts/verify.py`.
3. `config/sonoran/override.yml`, `config/sonoran/sonoran.env.in`, `scripts/sonoran_cleanup.py`.
4. efmesh-deploy `docs/STACK-CONTRACT.md`.
