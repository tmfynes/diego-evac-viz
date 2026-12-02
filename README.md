# diego-evac-viz (prototype)

Live visualization of Cloud Foundry Diego **actual LRPs** moving between
**cells** during a stemcell / compute drain. See `SPEC.md` for the full
design background (proven against the `om1` foundation on 2026-12-01).

Three UIs share one Flask app and `/api/snapshot` stream:

| View | Path | What it shows |
|------|------|----------------|
| **Track map** | `/` | WOPR-style cell silos, evacuation arcs, STARTING counts |
| **Classic columns** | `/classic` | Per-cell instance chips and a move log |
| **WebGL 3D** | `/3d` | Three.js holodeck: bloom, cell towers, voxel LRPs, 3D evac beams |

Hosted on basement:

- DEMO (fixture): https://diego-evac-viz.homelab1.fynesy.com/
- CAPI-only (no SSH): https://diego-evac-capi.homelab1.fynesy.com/ — UPS `cf-api`
- WebGL 3D (CAPI live): https://diego-evac-3d.homelab1.fynesy.com/ (`cf push -f manifest-3d.yml`, UPS `cf-api`)

## Run: DEMO mode

No BOSH/CF access required — replays `fixtures/bbs-snapshot.json` and
simulates one cell (`compute/0`) draining every ~2s: a few `RUNNING`
actual LRPs on that cell go `UNCLAIMED`, then land `RUNNING` on a
different cell with a new `instance_guid` on the next tick. Each such
transition is recorded in the move log.

```
pip install -r requirements.txt
DEMO=1 PORT=8080 python app.py
```

Open http://localhost:8080 (track map), http://localhost:8080/classic (column view), or http://localhost:8080/3d (WebGL).
`/api/snapshot` returns the full JSON snapshot, `/api/stream` is the SSE feed.

## Run: LIVE_BOSH mode

Run from a workstation (or the Hermes/operator box) that already has:

- the `bosh` CLI on `PATH`
- `BOSH_ENVIRONMENT`, `BOSH_CLIENT`, `BOSH_CLIENT_SECRET`, `BOSH_CA_CERT`
  already exported in the shell (the app never prompts for or logs these)
- network/auth access to `bosh ssh control/0` on the target foundation,
  and `cfdot` set up there (`source /var/vcap/jobs/cfdot/bin/setup`)

```
export DIEGO_EVAC_MODE=bosh
export CF_DEPLOYMENT=cf-b1e8c052dee0a9634d9b   # defaults to this if unset
PORT=8080 python app.py
```

Every poll (every ~3s) the app runs, over a single `bosh ssh control/0 -c`
session:

```
source /var/vcap/jobs/cfdot/bin/setup
cfdot cells
cfdot actual-lrps  | jq -M -c '{pg,idx,inst,cell,state,since,crash,addr}'
cfdot desired-lrps | jq -M -c '{pg,instances,mem,app,org,space,proc}'   # every ~30s only, cached
```

(`jq -M` always — no ANSI color ever emitted into logs or piped output.)
It also periodically runs `bosh -d $CF_DEPLOYMENT vms --json` to label
cells as `compute/N` + IP + stemcell (`cell_id` from `cfdot` is the BOSH
VM cid). `bosh ssh` output prefixes (`instance: stdout | ...`) and ANSI
codes are stripped before parsing. If a poll fails, the app keeps serving
the last good snapshot with `"error"` set rather than crashing.

If `DIEGO_EVAC_MODE=bosh` is set but the BOSH env vars aren't present,
the app falls back to DEMO mode automatically so it always starts up
with *something* working.

## Run: CAPI mode (`cf curl` equivalent, no SSH)

Uses Cloud Controller process stats only. Cells are instance `host` IPs.
`STARTING` is CAPI instance state (not Diego `CLAIMED`). Bind a UPS named
`cf-api`:

```json
{
  "api": "https://api.example.com",
  "login": "https://login.example.com",
  "username": "admin",
  "password": "...",
  "skip_ssl_validation": true
}
```

```
cf cups cf-api -p cf-api.json
cf push -f manifest-capi.yml
```

`DIEGO_EVAC_MODE=capi` (and `DEMO=0`). Locally, `CF_API` / `CF_USERNAME` /
`CF_PASSWORD` work without VCAP.

## Portable access: OM SSH vs BOSH director vs BBS mTLS

Three ways to reach `cfdot`/BBS on a TAS foundation, in increasing order
of directness (and decreasing portability):

1. **OM SSH** (not implemented in this prototype) — have Ops Manager SSH
   into a jumpbox/`control` VM for you (as done in `~/apps/bosh-task-viz`'s
   `om_ssh.py`, using `paramiko`). Needs only Ops Manager admin
   credentials; works even when you don't have direct network/BOSH CLI
   access. Left out of the first prototype on purpose — DEMO mode must
   work without it, and the `ops-manager-ssh` service should not be bound
   in `manifest.yml` until a live OM collector is implemented and tested.
2. **BOSH director SSH** (`LIVE_BOSH` mode, implemented here) — run
   `bosh ssh control/0 -c '...'` directly from a workstation that already
   has BOSH CLI auth. Needs `BOSH_ENVIRONMENT`/`BOSH_CLIENT`/
   `BOSH_CLIENT_SECRET`/`BOSH_CA_CERT` and network reach to the director.
   No paramiko/private key handling in this app at all.
3. **BBS mTLS** (not implemented) — talk to the Diego BBS API directly
   over `:8889` mTLS (e.g. from `control/0`, as noted in `SPEC.md`). Most
   direct and fastest to poll, but needs the BBS client cert/key
   distributed to wherever this app runs — the highest-trust, least
   portable option.

### What TAS access is required

- To run DEMO: none.
- To run LIVE_BOSH: BOSH director credentials with permission to `ssh`
  into `control/0` on the target deployment, and `cfdot` installed there
  (true on om1's `control/0`, `192.168.1.24`).
- Never required: OM/BOSH/SSH secrets, private keys, or BBS client certs
  printed to logs — this app does not do that in any mode.

## API

- `GET /health` → `{"status":"ok","mode":"demo|bosh"}`
- `GET /api/snapshot` → `{ts, mode, cells[], lrps[], moves[], unclaimed, error}`
- `GET /api/stream` → SSE `snapshot` events every 2-3s plus heartbeat comments

## Files

- `app.py` — Flask app + background `Poller` (diffs successive snapshots
  to derive `evacuating` and `moves`, independent of collector mode)
- `collector.py` — `DemoCollector` (fixture replay + simulated drain) and
  `BoshCollector` (live `bosh ssh` + `cfdot`)
- `static/index.html` — dark, single-page UI, no build step, no secrets
- `fixtures/bbs-snapshot.json` — captured actual/desired LRP snapshot from
  om1 (177 actuals, 160 desired)

## Deploy

```
cf push -f manifest.yml
```

Ships with `DEMO=1` in `manifest.yml` so a first push always works. To
point a pushed app at a real foundation, `cf unset-env diego-evac-viz DEMO`
and `cf set-env` the `DIEGO_EVAC_MODE`/`BOSH_*`/`CF_DEPLOYMENT` vars, then
restage — bearing in mind the app then needs network/auth reach to that
director's `bosh ssh`, which may not be available from inside TAS without
an OM SSH-style collector (see above).
