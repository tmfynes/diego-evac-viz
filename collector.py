"""Snapshot collectors for diego-evac-viz.

DemoCollector replays fixtures/bbs-snapshot.json and simulates a cell drain.
BoshCollector shells out to `bosh ssh control/0 -c '...cfdot...'` from the
operator workstation (BOSH_ENVIRONMENT/BOSH_CLIENT/BOSH_CLIENT_SECRET/
BOSH_CA_CERT are expected to already be set in the process environment).

Neither collector ever prints BOSH/OM/SSH credentials or private keys.
"""
import json
import os
import random
import re
import subprocess
import time
import uuid

FIXTURE_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "bbs-snapshot.json")

# Known Linux `compute/*` cell IPs on the proven om1 foundation (see SPEC.md).
KNOWN_COMPUTE_IPS = [
    "192.168.1.17",
    "192.168.1.18",
    "192.168.1.26",
    "192.168.1.27",
    "192.168.1.28",
    "192.168.1.39",
]
STEMCELL = "jammy/1.9041"


def _new_inst_guid():
    h = uuid.uuid4().hex
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:24]}"


class DemoCollector:
    """Replays the fixture and simulates one cell draining every poll()."""

    def __init__(self, drain_count=3):
        with open(FIXTURE_PATH) as f:
            data = json.load(f)
        self.actuals = [dict(a) for a in data["actuals"]]
        self.desired_by_pg = {d["pg"]: d for d in data["desired"]}
        self.drain_count = drain_count
        self.pending = []  # actuals unclaimed last tick, waiting to land elsewhere
        self._was_claimed = set()
        self._build_cell_registry()

    def _build_cell_registry(self):
        addr_by_cell = {}
        for a in self.actuals:
            if a["cell"] and a["addr"]:
                addr_by_cell.setdefault(a["cell"], a["addr"])

        self.cell_registry = {}
        for cid, addr in addr_by_cell.items():
            if addr in KNOWN_COMPUTE_IPS:
                idx = KNOWN_COMPUTE_IPS.index(addr)
                self.cell_registry[cid] = {
                    "ip": addr,
                    "bosh_instance": f"compute/{idx}",
                    "stemcell": STEMCELL,
                    "az": "AZ",
                }
            else:
                self.cell_registry[cid] = {"ip": addr, "bosh_instance": None, "stemcell": None, "az": None}

        compute_ids = [cid for cid, m in self.cell_registry.items() if m["bosh_instance"] == "compute/0"]
        self.drain_cell_id = compute_ids[0] if compute_ids else next(iter(self.cell_registry))
        self.other_compute_ids = [
            cid
            for cid, m in self.cell_registry.items()
            if m["bosh_instance"] is not None and cid != self.drain_cell_id
        ]

    def _promote_claimed(self):
        for item in self.actuals:
            key = (item.get("pg"), item.get("idx"))
            if item["state"] == "CLAIMED" and item["cell"] and key in self._was_claimed:
                item["state"] = "RUNNING"
                item["since"] = time.time_ns()

    def _claim_pending(self):
        for item in self.pending:
            target = random.choice(self.other_compute_ids)
            item["cell"] = target
            item["inst"] = _new_inst_guid()
            item["state"] = "CLAIMED"
            item["addr"] = self.cell_registry[target]["ip"]
            item["since"] = time.time_ns()
        self.pending = []

    def _drain_some(self):
        candidates = [a for a in self.actuals if a["cell"] == self.drain_cell_id and a["state"] == "RUNNING"]
        random.shuffle(candidates)
        for item in candidates[: self.drain_count]:
            item["cell"] = ""
            item["inst"] = ""
            item["state"] = "UNCLAIMED"
            item["addr"] = ""
            item["since"] = time.time_ns()
            self.pending.append(item)

    def poll(self):
        self._promote_claimed()
        self._claim_pending()
        self._drain_some()
        self._was_claimed = {
            (a.get("pg"), a.get("idx")) for a in self.actuals if a.get("state") == "CLAIMED"
        }

        cells = []
        for cid, meta in self.cell_registry.items():
            running = sum(1 for a in self.actuals if a["cell"] == cid and a["state"] == "RUNNING")
            starting = sum(1 for a in self.actuals if a["cell"] == cid and a["state"] == "CLAIMED")
            other = sum(
                1
                for a in self.actuals
                if a["cell"] == cid and a["state"] not in ("RUNNING", "CLAIMED")
            )
            cells.append(
                {
                    "id": cid,
                    "ip": meta["ip"],
                    "bosh_instance": meta["bosh_instance"],
                    "stemcell": meta["stemcell"],
                    "az": meta.get("az") or "AZ",
                    "present": True,
                    "evacuating": cid == self.drain_cell_id,
                    "n_running": running,
                    "n_starting": starting,
                    "n_other": other,
                }
            )

        lrps = []
        for a in self.actuals:
            d = self.desired_by_pg.get(a["pg"], {})
            lrps.append(
                {
                    "pg": a["pg"],
                    "idx": a["idx"],
                    "inst": a["inst"],
                    "cell": a["cell"],
                    "state": a["state"],
                    "app": d.get("app"),
                    "org": d.get("org"),
                    "space": d.get("space"),
                    "proc": d.get("proc"),
                    "addr": a["addr"],
                    "mem": d.get("mem") or 0,
                }
            )

        return {"mode": "demo", "cells": cells, "lrps": lrps, "error": None}


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_SSH_PREFIX_RE = re.compile(r"^[^:]+:\s*(?:stdout|stderr)\s*\|\s?")


def _clean_ssh_output(raw):
    lines = []
    for line in raw.splitlines():
        line = _ANSI_RE.sub("", line)
        line = _SSH_PREFIX_RE.sub("", line)
        lines.append(line)
    return "\n".join(lines)


class BoshCollector:
    """Live mode: `bosh ssh control/0 -c '...cfdot...'` + `bosh vms --json`.

    Requires the bosh CLI on PATH and BOSH_ENVIRONMENT / BOSH_CLIENT /
    BOSH_CLIENT_SECRET / BOSH_CA_CERT already exported in this process's
    environment. Never logs those values or ssh/private-key material.
    """

    ACTUAL_JQ = (
        "cfdot actual-lrps | jq -M -c "
        "'{pg:.process_guid,idx:.index,inst:.instance_guid,cell:.cell_id,"
        "state:.state,since:.since,crash:.crash_count,addr:.address}'"
    )
    DESIRED_JQ = (
        "cfdot desired-lrps | jq -M -c "
        "'{pg:.process_guid,instances:.instances,mem:.memory_mb,"
        "app:(.metric_tags.app_name.static // null),"
        "org:.metric_tags.organization_name.static,"
        "space:.metric_tags.space_name.static,"
        "proc:(.metric_tags.process_type.static // null)}'"
    )

    def __init__(self, deployment=None, ssh_target="control/0", timeout=45, desired_ttl=30, vm_ttl=30):
        self.deployment = deployment or os.environ.get("CF_DEPLOYMENT", "cf-b1e8c052dee0a9634d9b")
        self.ssh_target = ssh_target
        self.timeout = timeout
        self.desired_ttl = desired_ttl
        self.vm_ttl = vm_ttl
        self._desired_cache = {}
        self._desired_cache_ts = 0
        self._vm_registry = {}
        self._vm_registry_ts = 0

    def _run(self, args):
        try:
            res = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout)
            return res.returncode, res.stdout, res.stderr
        except (subprocess.TimeoutExpired, OSError):
            return 1, "", "collector command failed"

    def _refresh_vm_registry(self):
        if self._vm_registry and (time.time() - self._vm_registry_ts) < self.vm_ttl:
            return
        rc, out, _err = self._run(["bosh", "-d", self.deployment, "vms", "--json"])
        if rc != 0:
            return
        try:
            doc = json.loads(out)
        except ValueError:
            return
        tables = doc.get("Tables") or []
        rows = tables[0].get("Rows", []) if tables else []
        reg = {}
        for row in rows:
            inst = row.get("instance") or ""
            # cell_id == BOSH instance UUID (compute/<uuid>), not vsphere vm_cid
            cid = inst.split("/", 1)[-1] if "/" in inst else ""
            if not cid:
                continue
            ips = row.get("ips", "")
            ip = ips.split(",")[0].strip() if ips else None
            reg[cid] = {
                "ip": ip,
                "bosh_instance": inst,
                "stemcell": row.get("stemcell"),
                "az": row.get("az"),
            }
        if reg:
            self._vm_registry = reg
            self._vm_registry_ts = time.time()

    def _ssh_cfdot(self, include_desired):
        remote_cmds = [
            "source /var/vcap/jobs/cfdot/bin/setup",
            "export PATH=/var/vcap/packages/cfdot/bin:$PATH",
            "echo ===CELLS===",
            "cfdot cells | jq -M -c '{cell_id,rep_address,zone}'",
            "echo ===ACTUALS===",
            self.ACTUAL_JQ,
        ]
        if include_desired:
            remote_cmds += ["echo ===DESIRED===", self.DESIRED_JQ]
        remote_script = "\n".join(remote_cmds)
        return self._run(["bosh", "-d", self.deployment, "ssh", self.ssh_target, "-c", remote_script])

    @staticmethod
    def _parse_sections(cleaned):
        sections = {"CELLS": [], "ACTUALS": [], "DESIRED": []}
        current = None
        for line in cleaned.splitlines():
            s = line.strip()
            if s in ("===CELLS===", "===ACTUALS===", "===DESIRED==="):
                current = s.strip("=")
                continue
            if current and s:
                sections[current].append(s)
        return sections

    def poll(self):
        now = time.time()
        self._refresh_vm_registry()
        include_desired = (not self._desired_cache) or (now - self._desired_cache_ts) >= self.desired_ttl

        rc, out, _err = self._ssh_cfdot(include_desired)
        if rc != 0:
            return {"mode": "bosh", "cells": [], "lrps": [], "error": "collector error (see server logs)"}

        sections = self._parse_sections(_clean_ssh_output(out))

        present_cell_ids = set()
        zone_by_cell = {}
        for line in sections["CELLS"]:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            cid = obj.get("cell_id") if isinstance(obj, dict) else None
            if cid:
                present_cell_ids.add(cid)
                if obj.get("zone"):
                    zone_by_cell[cid] = obj["zone"]

        if include_desired:
            desired = {}
            for line in sections["DESIRED"]:
                try:
                    d = json.loads(line)
                    desired[d["pg"]] = d
                except (ValueError, KeyError):
                    continue
            if desired:
                self._desired_cache = desired
                self._desired_cache_ts = now

        actuals = []
        for line in sections["ACTUALS"]:
            try:
                actuals.append(json.loads(line))
            except ValueError:
                continue

        cell_counts = {}
        lrps = []
        for a in actuals:
            cid = a.get("cell") or ""
            if cid:
                counts = cell_counts.setdefault(cid, {"running": 0, "starting": 0, "other": 0})
                st = a.get("state")
                if st == "RUNNING":
                    counts["running"] += 1
                elif st == "CLAIMED":
                    counts["starting"] += 1
                else:
                    counts["other"] += 1
            d = self._desired_cache.get(a.get("pg"), {})
            lrps.append(
                {
                    "pg": a.get("pg"),
                    "idx": a.get("idx"),
                    "inst": a.get("inst"),
                    "cell": a.get("cell"),
                    "state": a.get("state"),
                    "app": d.get("app"),
                    "org": d.get("org"),
                    "space": d.get("space"),
                    "proc": d.get("proc"),
                    "addr": a.get("addr"),
                    "mem": d.get("mem") or 0,
                }
            )

        all_ids = present_cell_ids | set(cell_counts)
        cells = []
        for cid in all_ids:
            meta = self._vm_registry.get(cid, {})
            counts = cell_counts.get(cid, {"running": 0, "starting": 0, "other": 0})
            cells.append(
                {
                    "id": cid,
                    "ip": meta.get("ip"),
                    "bosh_instance": meta.get("bosh_instance"),
                    "stemcell": meta.get("stemcell"),
                    "az": meta.get("az") or zone_by_cell.get(cid),
                    "present": cid in present_cell_ids,
                    "evacuating": None,  # let app.py's Poller infer this from history
                    "n_running": counts["running"],
                    "n_starting": counts["starting"],
                    "n_other": counts["other"],
                }
            )

        return {"mode": "bosh", "cells": cells, "lrps": lrps, "error": None}
