# EF Mesh stack, local. See README.md.
.PHONY: up down down-volumes seed verify logs status screenshots init config chain
# scripts/lib.sh finds the stack from $0, which is "sh" inside the `sh -c` recipes below: tell it instead.
export EFMESH_STACK := $(CURDIR)

up:            ## containers (load-gated) + native apps
	sh scripts/up.sh
down:          ## stop everything, remove containers + networks (data volumes kept)
	sh scripts/down.sh
down-volumes:  ## ... and delete all stored data (TimescaleDB volume, ingest DB)
	sh scripts/down.sh --volumes
seed:          ## synthetic festival traffic through the broker (efmesh-ingest/tests/synth.py)
	sh scripts/run.sh seed
verify:        ## checks: ingest counts, Sonoran nodes/precision, no squad/PKI, busy file internal, organiser heat export
	sh scripts/run.sh verify
screenshots:   ## headless Sonoran screenshots -> screenshots/
	sh scripts/run.sh screenshots
chain:         ## whole chain end to end: EF-setup sim nodes -> mesh -> phone uplink -> broker -> ingest -> Sonoran (chain/README.md)
	sh chain/run.sh
logs:          ## tail every log (containers + native)
	sh scripts/logs.sh
status:
	sh scripts/native.sh status; sh -c '. scripts/lib.sh; dc ps'
init:
	../efmesh-ingest/.venv/bin/python scripts/init.py --mode local
config:        ## validate the production compose model, every profile (no containers), and the local merge
	sh -c '. scripts/lib.sh; docker compose --project-directory "$$STACK" -f "$$STACK/compose.yml" --profile "*" config --quiet && dc --profile "*" config --quiet && echo compose OK'
