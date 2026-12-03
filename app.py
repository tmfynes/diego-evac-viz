"""diego-evac-viz: live visualization of Diego actual LRPs moving between
cells during a compute drain. See SPEC.md and README.md.

Never logs BOSH/OM/SSH secrets.
"""
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone

from flask import Flask, Response, jsonify, request, send_from_directory

from collector import BoshCollector, DemoCollector
from capi_collector import CapiCollector, load_cf_api_creds

PORT = int(os.environ.get("PORT", "8080"))
EVAC_STICKY_SECONDS = 10


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def choose_mode():
    if os.environ.get("DEMO") == "1":
        return "demo"
    # Explicit bosh must win over CF_API in the process env (Hermes .env).
    if os.environ.get("DIEGO_EVAC_MODE") == "bosh" and all(
        os.environ.get(v) for v in ("BOSH_ENVIRONMENT", "BOSH_CLIENT", "BOSH_CLIENT_SECRET")
    ):
        return "bosh"
    if os.environ.get("DIEGO_EVAC_MODE") == "capi" or load_cf_api_creds():
        return "capi"
    return "demo"


class Poller:
    """Polls a collector on a background thread and derives evacuating/move
    state by diffing successive snapshots, independent of collector mode."""

    def __init__(self, collector, interval):
        self.collector = collector
        self.interval = interval
        self.lock = threading.Lock()
        self.snapshot = {
            "ts": _now_iso(),
            "mode": "starting",
            "cells": [],
            "lrps": [],
            "moves": [],
            "unclaimed": 0,
            "error": None,
        }
        self.known_cells = {}  # cell_id -> registry entry
        self.last_running = {}  # (pg, idx) -> (cell, inst)
        self.moves = deque(maxlen=200)
        self._stop = False

    def start(self):
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()

    def stop(self):
        self._stop = True

    def _loop(self):
        while not self._stop:
            try:
                self._poll_once()
            except Exception as exc:  # keep serving stale data rather than crash
                with self.lock:
                    self.snapshot["error"] = f"poll failed: {exc}"
            time.sleep(self.interval)

    def _poll_once(self):
        raw = self.collector.poll()
        now = time.time()

        seen_ids = set()
        for c in raw["cells"]:
            cid = c["id"]
            seen_ids.add(cid)
            kc = self.known_cells.setdefault(cid, {})
            if c.get("ip"):
                kc["ip"] = c["ip"]
            if c.get("bosh_instance"):
                kc["bosh_instance"] = c["bosh_instance"]
            if c.get("stemcell"):
                kc["stemcell"] = c["stemcell"]
            if c.get("az"):
                kc["az"] = c["az"]
            if c.get("stack"):
                kc["stack"] = c["stack"]
            kc["present"] = True
            kc["n_running"] = c.get("n_running", 0)
            kc["n_starting"] = c.get("n_starting", 0)
            kc["n_other"] = c.get("n_other", 0)

            evac_signal = c.get("evacuating")
            if evac_signal is None:
                prev_running = kc.get("_prev_running")
                evac_signal = prev_running is not None and kc["n_running"] < prev_running
            if evac_signal:
                kc["evac_until"] = now + EVAC_STICKY_SECONDS
            kc["_prev_running"] = kc["n_running"]

        for cid, kc in self.known_cells.items():
            if cid not in seen_ids:
                was_present = kc.get("present", False)
                kc["present"] = False
                kc["n_running"] = 0
                kc["n_starting"] = 0
                kc["n_other"] = 0
                kc["mem_mb"] = 0
                kc["mem_used_mb"] = 0
                if was_present:
                    kc["evac_until"] = now + EVAC_STICKY_SECONDS

        for l in raw["lrps"]:
            st = l.get("state")
            if st not in ("RUNNING", "CLAIMED", "STARTING") or not l.get("cell"):
                continue
            key = (l["pg"], l["idx"])
            prev = self.last_running.get(key)
            cur = (l["cell"], l.get("inst"))
            if prev is not None and prev != cur and prev[0] and cur[0] and prev[0] != cur[0]:
                self.moves.appendleft(
                    {
                        "ts": _now_iso(),
                        "app": l.get("app"),
                        "org": l.get("org"),
                        "space": l.get("space"),
                        "idx": l["idx"],
                        "from_cell": prev[0],
                        "to_cell": cur[0],
                        "from_inst": prev[1],
                        "to_inst": cur[1],
                        "state": st,
                    }
                )
            self.last_running[key] = cur

        mem_by = {}
        used_by = {}
        for l in raw["lrps"]:
            cid = l.get("cell")
            if not cid:
                continue
            mem_by[cid] = mem_by.get(cid, 0) + int(l.get("mem") or 0)
            if l.get("mem_used") is not None:
                used_by[cid] = used_by.get(cid, 0) + int(l.get("mem_used") or 0)
        for cid, kc in self.known_cells.items():
            kc["mem_mb"] = mem_by.get(cid, 0)
            kc["mem_used_mb"] = used_by.get(cid, 0)

        cells_out = []
        for cid, kc in self.known_cells.items():
            cells_out.append(
                {
                    "id": cid,
                    "ip": kc.get("ip"),
                    "bosh_instance": kc.get("bosh_instance"),
                    "stemcell": kc.get("stemcell"),
                    "stack": kc.get("stack"),
                    "az": kc.get("az"),
                    "present": kc.get("present", False),
                    "evacuating": kc.get("evac_until", 0) > now,
                    "n_running": kc.get("n_running", 0),
                    "n_starting": kc.get("n_starting", 0),
                    "n_other": kc.get("n_other", 0),
                    "mem_mb": kc.get("mem_mb", 0),
                    "mem_used_mb": kc.get("mem_used_mb", 0),
                }
            )
        cells_out.sort(key=lambda c: (c["bosh_instance"] is None, c["bosh_instance"] or "", c["id"]))

        unclaimed = sum(1 for l in raw["lrps"] if l["state"] == "UNCLAIMED")

        with self.lock:
            self.snapshot = {
                "ts": _now_iso(),
                "mode": raw["mode"],
                "cells": cells_out,
                "lrps": raw["lrps"],
                "moves": list(self.moves),
                "unclaimed": unclaimed,
                "error": raw.get("error"),
            }

    def get_snapshot(self):
        with self.lock:
            return self.snapshot


MODE = choose_mode()
if MODE == "demo":
    collector = DemoCollector()
    interval = 2
elif MODE == "capi":
    collector = CapiCollector()
    interval = 6
else:
    collector = BoshCollector()
    interval = 3
poller = Poller(collector, interval=interval)
poller.start()

app = Flask(__name__, static_folder="static", static_url_path="/static")


@app.route("/")
def index():
    host = (request.host or "").split(":")[0]
    if host.startswith("diego-evac-classic"):
        return send_from_directory(app.static_folder, "classic.html")
    if host.startswith("diego-evac-3d"):
        return send_from_directory(app.static_folder, "3d.html")
    return send_from_directory(app.static_folder, "index.html")


@app.route("/classic")
def classic():
    return send_from_directory(app.static_folder, "classic.html")


@app.route("/track")
def track():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/3d")
def webgl3d():
    return send_from_directory(app.static_folder, "3d.html")


@app.route("/health")
def health():
    return jsonify(status="ok", mode=MODE)


@app.route("/api/snapshot")
def snapshot():
    return jsonify(poller.get_snapshot())


@app.route("/api/stream")
def stream():
    def gen():
        while True:
            snap = poller.get_snapshot()
            yield f"event: snapshot\ndata: {json.dumps(snap)}\n\n"
            yield ": heartbeat\n\n"
            time.sleep(poller.interval)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    return Response(gen(), mimetype="text/event-stream", headers=headers)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
