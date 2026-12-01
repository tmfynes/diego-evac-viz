# diego-evac-viz (prototype)

Live visualization of Cloud Foundry Diego **actual LRPs** moving between **cells** during a stemcell / compute drain (BOSH `compute` instance group on TAS small-footprint).

## Proven on om1 (2026-12-01)

- Foundation: Ops Manager `om1v11` `192.168.1.20`, BOSH director `192.168.1.21`, TAS `cf-b1e8c052dee0a9634d9b`, diego 11.2.0, jammy stemcell 1.9041.
- 6 Linux cells = BOSH `compute/*` (cell_id == BOSH VM cid). IPs `.17 .18 .26 .27 .28 .39`.
- BBS + `cfdot` live on **`control/0`** (`192.168.1.24`). BBS listen `:8889` (mTLS). `source /var/vcap/jobs/cfdot/bin/setup`.
- Snapshot: 177 actual LRPs (166 RUNNING, 7 CRASHED, 4 UNCLAIMED), 160 desired. Desired `metric_tags.*.static` has `app_name`, `organization_name`, `space_name`, `process_type`.
- Do **not** Apply Changes or drain a cell. Do **not** print OM/BOSH/SSH secrets.

## What to build

Python 3.11 Flask app (same shape as `~/apps/bosh-task-viz`):

- `Procfile`: `web: python app.py`
- `runtime.txt`: `python-3.11.17` (basement python_buildpack; 3.11.16 fails compile)
- `requirements.txt`: flask, (paramiko only if OM-SSH collector is included)
- bind `0.0.0.0:$PORT` (default 8080)
- `manifest.yml` name `diego-evac-viz`, 256M, disk 1G, stack cflinuxfs4, python_buildpack, host `diego-evac-viz`. Do **not** bind `ops-manager-ssh` in the first prototype unless live OM collector is implemented and tested; DEMO must work without it.
- `PYTHONUNBUFFERED=1`

### Modes

1. **DEMO** (`DEMO=1` or no collector creds): replay `fixtures/bbs-snapshot.json` plus a **simulated drain** of one cell:
   - Every ~2s, take a few RUNNING actuals on the chosen cell, set them UNCLAIMED (empty cell), then on the next tick place them RUNNING on a different cell with a **new** `instance_guid`.
   - Emit a `moves` list so the UI can draw “from cell A → cell B”.
2. **LIVE_BOSH** (`DIEGO_EVAC_MODE=bosh`): from the Hermes/operator workstation, `bosh -d $CF_DEPLOYMENT ssh control/0 -c '...'` using env already in the process (`BOSH_ENVIRONMENT`, `BOSH_CLIENT`, `BOSH_CLIENT_SECRET`, `BOSH_CA_CERT`). Default deployment `cf-b1e8c052dee0a9634d9b`. Commands (jq **`-M`**, never color):
   ```
   source /var/vcap/jobs/cfdot/bin/setup
   cfdot cells
   cfdot actual-lrps | jq -M -c '{pg:.process_guid,idx:.index,inst:.instance_guid,cell:.cell_id,state:.state,since:.since,crash:.crash_count,addr:.address}'
   cfdot desired-lrps | jq -M -c '{pg:.process_guid,instances:.instances,mem:.memory_mb,app:(.metric_tags.app_name.static // null),org:.metric_tags.organization_name.static,space:.metric_tags.space_name.static,proc:(.metric_tags.process_type.static // null)}'
   ```
   Also `bosh -d $CF_DEPLOYMENT vms --json` to label cells as `compute/N` + IP + stemcell. Strip `bosh ssh` `stdout |` prefixes and ANSI. Timeout ~45s. Poll every 3s. Cache desired-lrps names (refresh every ~30s).
3. Optional later (do not block DEMO): OM SSH collector copied from `~/apps/bosh-task-viz/om_ssh.py` running `bash -lc 'bosh -d ... ssh control/0 -c ...'` on the OM VM. Never log private keys.

### API

- `GET /health` → `{"status":"ok","mode":"demo|bosh"}`
- `GET /api/snapshot` JSON:
  ```
  {
    "ts": iso,
    "mode": "...",
    "cells": [{"id","ip","bosh_instance","stemcell","present","evacuating","n_running","n_other"}],
    "lrps": [{"pg","idx","inst","cell","state","app","org","space","proc","addr"}],
    "moves": [{"ts","app","org","space","idx","from_cell","to_cell","from_inst","to_inst","state"}],
    "unclaimed": n,
    "error": null
  }
  ```
- `GET /api/stream` SSE: `snapshot` events every 2–3s + heartbeat comments.

Detect **evacuating**: cell was `present` and now missing from `cfdot cells` but still has actuals, or many UNCLAIMED with empty `cell`. Highlight in UI.

Detect **move**: same `(pg, idx)` changes `cell` or `inst` vs previous snapshot. Keep last ~200 moves.

### UI (`static/index.html`)

Dark, no build step. One page:

- Header: mode, actual LRP counts by state, poll age.
- **Columns = cells** (linux compute first). Each column: `compute` label, IP, stemcell, running count. Evacuating column: amber/red, “DRAINING”.
- Chips = instances (`org/space/app #idx` truncated). Color by state (RUNNING green, CRASHED red, UNCLAIMED gray, CLAIMED yellow).
- Right or bottom **move log**: `app #idx  cellA → cellB` with time.
- SSE with 2s poll fallback to `/api/snapshot`.

No auth. No secrets in HTML. Do not dump env from desired LRPs.

## Files

- `app.py` poller + flask
- `collector.py` demo + bosh ssh
- `static/index.html` (+ tiny css/js inline ok)
- `fixtures/bbs-snapshot.json` (already copied)
- README: how to run DEMO, LIVE_BOSH, portable access (OM SSH vs BOSH director vs BBS mTLS), what TAS access is required.

## Run locally

```
DEMO=1 PORT=8080 python app.py
```
