"""Cloud Foundry CAPI collector (cf curl equivalent). No BOSH/SSH.

Credentials from a user-provided service named `cf-api` in VCAP_SERVICES,
or CF_API / CF_USERNAME / CF_PASSWORD / CF_SKIP_SSL_VALIDATION in env.
Never logs passwords or tokens.
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed


SERVICE_NAME = "cf-api"


def load_cf_api_creds(vcap_services_json=None):
    raw = vcap_services_json if vcap_services_json is not None else os.environ.get("VCAP_SERVICES")
    creds = None
    if raw:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = {}
        candidates = []
        for services in (data or {}).values():
            if isinstance(services, list):
                candidates.extend(services)
        fallback = None
        for svc in candidates:
            if not isinstance(svc, dict):
                continue
            c = svc.get("credentials") or {}
            if not isinstance(c, dict):
                continue
            if svc.get("name") == SERVICE_NAME and (c.get("api") or c.get("api_url")):
                creds = c
                break
            if fallback is None and (c.get("api") or c.get("api_url")) and c.get("password") and c.get("username"):
                fallback = c
        if creds is None:
            creds = fallback
    if creds is None:
        api = os.environ.get("CF_API")
        user = os.environ.get("CF_USERNAME")
        pw = os.environ.get("CF_PASSWORD")
        if api and user and pw:
            creds = {
                "api": api,
                "username": user,
                "password": pw,
                "skip_ssl_validation": os.environ.get("CF_SKIP_SSL_VALIDATION", "").lower() in ("1", "true", "yes"),
            }
    if not creds:
        return None
    api = (creds.get("api") or creds.get("api_url") or "").rstrip("/")
    login = (creds.get("login") or creds.get("authorization_endpoint") or "").rstrip("/")
    if api and not login:
        # TAS default: api.X -> login.X
        login = api.replace("://api.", "://login.", 1)
    skip = creds.get("skip_ssl_validation")
    if isinstance(skip, str):
        skip = skip.lower() in ("1", "true", "yes")
    return {
        "api": api,
        "login": login,
        "username": creds.get("username") or creds.get("user"),
        "password": creds.get("password"),
        "skip_ssl": bool(skip) if skip is not None else True,
    }


class CapiCollector:
    """Poll CAPI process stats; cells are identified by instance `host` IP."""

    def __init__(self, creds=None, timeout=45, workers=16):
        self.creds = creds or load_cf_api_creds()
        if not self.creds or not self.creds.get("password"):
            raise RuntimeError("cf-api credentials missing")
        self.timeout = timeout
        self.workers = workers
        self._token = None
        self._token_exp = 0
        self._ctx = ssl._create_unverified_context() if self.creds["skip_ssl"] else ssl.create_default_context()
        self._spaces = {}
        self._orgs = {}
        self._spaces_ts = 0

    def _request(self, method, url, data=None, headers=None, form=False):
        hdrs = dict(headers or {})
        body = None
        if data is not None:
            if form:
                body = urllib.parse.urlencode(data).encode()
                hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
            else:
                body = json.dumps(data).encode()
                hdrs.setdefault("Content-Type", "application/json")
        hdrs.setdefault("User-Agent", "diego-evac-capi")
        req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            err = e.read()[:300]
            raise RuntimeError(f"CAPI {method} {url} HTTP {e.code}") from e

    def _ensure_token(self):
        now = time.time()
        if self._token and now < self._token_exp - 60:
            return
        login = self.creds["login"]
        import base64

        basic = base64.b64encode(b"cf:").decode()
        doc = self._request(
            "POST",
            login + "/oauth/token",
            data={
                "grant_type": "password",
                "username": self.creds["username"],
                "password": self.creds["password"],
            },
            headers={"Authorization": "Basic " + basic},
            form=True,
        )
        self._token = doc.get("access_token")
        if not self._token:
            raise RuntimeError("UAA token missing")
        self._token_exp = now + int(doc.get("expires_in") or 600)

    def _capi(self, path):
        self._ensure_token()
        url = self.creds["api"] + path if path.startswith("/") else path
        return self._request(
            "GET",
            url,
            headers={"Authorization": "Bearer " + self._token},
        )

    def _paginate(self, path):
        out = []
        next_url = path
        while next_url:
            doc = self._capi(next_url)
            out.extend(doc.get("resources") or [])
            nxt = ((doc.get("pagination") or {}).get("next") or {}).get("href")
            if not nxt:
                break
            # nxt is absolute
            api = self.creds["api"]
            next_url = nxt[len(api) :] if nxt.startswith(api) else nxt
        return out

    def _refresh_orgs_spaces(self):
        if self._spaces and (time.time() - self._spaces_ts) < 120:
            return
        orgs = {o["guid"]: o.get("name") for o in self._paginate("/v3/organizations?per_page=100")}
        spaces = {}
        for s in self._paginate("/v3/spaces?per_page=100"):
            og = ((s.get("relationships") or {}).get("organization") or {}).get("data") or {}
            spaces[s["guid"]] = {"name": s.get("name"), "org": orgs.get(og.get("guid"), "?")}
        self._orgs = orgs
        self._spaces = spaces
        self._spaces_ts = time.time()

    def _stats(self, process_guid):
        try:
            doc = self._capi(f"/v3/processes/{process_guid}/stats")
        except RuntimeError:
            return []
        return doc.get("resources") or []

    def poll(self):
        self._refresh_orgs_spaces()
        apps = {
            a["guid"]: a
            for a in self._paginate("/v3/apps?per_page=100")
            if a.get("state") == "STARTED"
        }
        processes = self._paginate("/v3/processes?per_page=100")
        jobs = []
        meta = {}
        for p in processes:
            app_guid = (((p.get("relationships") or {}).get("app") or {}).get("data") or {}).get("guid")
            if not app_guid or app_guid not in apps:
                continue
            if not p.get("instances"):
                continue
            app = apps[app_guid]
            sp = ((app.get("relationships") or {}).get("space") or {}).get("data") or {}
            space = self._spaces.get(sp.get("guid")) or {"name": "?", "org": "?"}
            pg = f"{app_guid}-{p.get('type') or 'web'}"
            meta[p["guid"]] = {
                "pg": pg,
                "app": app.get("name"),
                "org": space.get("org"),
                "space": space.get("name"),
                "proc": p.get("type") or "web",
                "stack": ((app.get("lifecycle") or {}).get("data") or {}).get("stack"),
                "mem": p.get("memory_in_mb") or 0,
            }
            jobs.append(p["guid"])

        lrps = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = {pool.submit(self._stats, guid): guid for guid in jobs}
            for fut in as_completed(futs):
                guid = futs[fut]
                info = meta[guid]
                try:
                    rows = fut.result()
                except Exception:
                    continue
                for r in rows:
                    host = r.get("host") or ""
                    st = r.get("state") or "UNKNOWN"
                    usage = r.get("usage") if isinstance(r.get("usage"), dict) else {}
                    mem = info.get("mem") or 0
                    quota = r.get("mem_quota")
                    if not mem and isinstance(quota, (int, float)) and quota > 0:
                        mem = int(quota / (1024 * 1024))
                    used = None
                    raw_used = usage.get("mem")
                    if isinstance(raw_used, (int, float)):
                        used = int(raw_used / (1024 * 1024))
                    lrps.append(
                        {
                            "pg": info["pg"],
                            "idx": r.get("index") if r.get("index") is not None else 0,
                            "inst": r.get("instance_guid") or "",
                            "cell": host,
                            "state": st,
                            "app": info["app"],
                            "org": info["org"],
                            "space": info["space"],
                            "proc": info["proc"],
                            "addr": host,
                            "stack": info.get("stack"),
                            "mem": mem,
                            "mem_used": used,
                        }
                    )

        cell_counts = {}
        cell_stacks = {}
        for a in lrps:
            cid = a.get("cell") or ""
            if not cid:
                continue
            counts = cell_counts.setdefault(cid, {"running": 0, "starting": 0, "other": 0})
            st = a.get("state")
            if st == "RUNNING":
                counts["running"] += 1
            elif st == "STARTING":
                counts["starting"] += 1
            else:
                counts["other"] += 1
            if a.get("stack"):
                cell_stacks.setdefault(cid, Counter())[a["stack"]] += 1

        cells = []
        for cid, counts in cell_counts.items():
            stacks = cell_stacks.get(cid) or Counter()
            stack = stacks.most_common(1)[0][0] if stacks else None
            cells.append(
                {
                    "id": cid,
                    "ip": cid,
                    "bosh_instance": cid,
                    "stemcell": None,
                    "stack": stack,
                    "az": None,
                    "present": True,
                    "evacuating": None,
                    "n_running": counts["running"],
                    "n_starting": counts["starting"],
                    "n_other": counts["other"],
                }
            )
        return {"mode": "capi", "cells": cells, "lrps": lrps, "error": None}
