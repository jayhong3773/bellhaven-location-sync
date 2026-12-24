"""Thin client for the CRM sandbox API (stdlib only)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from config import API_BASE, API_TOKEN, SITE_BASE

MUTABLE = {"name", "parent_id", "status", "note", "care_type", "phone", "billing_street",
           "billing_city", "billing_state", "billing_zip", "chow_current_account",
           "duplicate_of_account"}


class CRMError(RuntimeError):
    pass


def _req(method: str, path: str, body: dict | None = None, retries: int = 3):
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for i in range(retries):
        req = urllib.request.Request(
            API_BASE + path, data=data, method=method,
            headers={"Authorization": f"Bearer {API_TOKEN}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode() or "null")
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")
            if e.code < 500:  # client errors are not retryable
                raise CRMError(f"{method} {path} -> {e.code}: {msg}") from None
            last = f"{e.code}: {msg}"
        except urllib.error.URLError as e:
            last = str(e)
        # Only GETs are retried blindly; a failed POST may have landed, so don't double-create.
        if method != "GET":
            break
        time.sleep(1.5 * (i + 1))
    raise CRMError(f"{method} {path} failed: {last}")


def list_accounts(**filters) -> list[dict]:
    out, page = [], 1
    while True:
        qs = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in filters.items())
        d = _req("GET", f"/accounts?page={page}&page_size=200&{qs}")
        out += d["data"]
        if len(out) >= d["total"] or not d["data"]:
            return out
        page += 1


def list_contacts() -> list[dict]:
    out, page = [], 1
    while True:
        d = _req("GET", f"/contacts?page={page}&page_size=200")
        out += d["data"]
        if len(out) >= d["total"] or not d["data"]:
            return out
        page += 1


def get_account(account_id: str) -> dict:
    return _req("GET", f"/accounts/{account_id}")


def patch_account(account_id: str, fields: dict) -> dict:
    bad = set(fields) - MUTABLE
    if bad:
        raise CRMError(f"not mutable: {bad}")
    return _req("PATCH", f"/accounts/{account_id}", fields)


def create_account(fields: dict) -> dict:
    return _req("POST", "/accounts", fields)


def browser_url(account_id: str) -> str:
    return f"{SITE_BASE}/crm/{API_TOKEN}/accounts/{account_id}"


if __name__ == "__main__":
    # Connection check: `python crm.py`
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    print(_req("GET", "/me"))
    accts = list_accounts()
    print(f"{len(accts)} accounts reachable via {API_BASE}")
