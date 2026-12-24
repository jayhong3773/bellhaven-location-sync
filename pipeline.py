"""Daily pipeline: scrape website -> pull CRM -> match -> queue proposals.

  python pipeline.py run       # safe to run any number of times; never writes to the CRM
  python pipeline.py status    # queue summary

Writes to the CRM happen only in apply_proposal(), which only the review app calls,
and only for a proposal a human approved.
"""
from __future__ import annotations

import json
import sys

import crm
import matching
import scraper
import store
from config import BELLHAVEN_PARENT_NAME


def run() -> dict:
    locs = scraper.scrape()
    if len(locs) < 10:  # guard: a broken scrape must not flag every account as "no longer listed"
        raise SystemExit(f"Scrape returned only {len(locs)} locations; aborting without touching the queue.")
    accounts = crm.list_accounts()
    contacts = crm.list_contacts()
    proposals = matching.build_proposals(locs, accounts, contacts, BELLHAVEN_PARENT_NAME)
    con = store.connect()
    stats = store.upsert_run(con, proposals, len(locs), len(accounts))
    print(f"locations={len(locs)} accounts={len(accounts)} proposals={len(proposals)} {stats}")
    return stats


def _account(resp: dict) -> dict:
    return resp.get("data", resp) if isinstance(resp, dict) else resp


def apply_proposal(con, key: str, comment: str = "") -> tuple[bool, str]:
    """Apply an approved proposal. Re-reads each target account first and refuses if the
    fields we are about to change no longer hold the values the reviewer saw (no blind overwrites)."""
    p = store.get(con, key)
    if p is None or p["status"] != "pending":
        return False, "Proposal is not pending."
    actions = json.loads(p["actions"])
    # 1) precondition check before any write
    for a in actions:
        if a["op"] == "patch":
            live = _account(crm.get_account(a["account_id"]))
            drift = {k: (v, live.get(k)) for k, v in a.get("before", {}).items() if (live.get(k) or "") != (v or "")}
            if drift:
                msg = f"CRM changed since proposal on {a['account_id']}: {drift}. Re-run the pipeline."
                store.decide(con, key, "stale", comment, msg)
                return False, msg
    # 2) writes
    log, new_id = [], None
    try:
        for a in actions:
            if a["op"] == "create":
                resp = _account(crm.create_account(a["set"]))
                new_id = resp.get("account_id") or resp.get("id")
                log.append(f"created {new_id}")
            else:
                fields = {k: (new_id if v == "$new" else v) for k, v in a["set"].items()}
                crm.patch_account(a["account_id"], fields)
                log.append(f"patched {a['account_id']} {sorted(fields)}")
    except crm.CRMError as e:
        store.decide(con, key, "failed", comment, "; ".join(log + [str(e)]))
        return False, str(e)
    store.decide(con, key, "approved", comment, "; ".join(log))
    # approving one alternative supersedes its siblings
    if p["grp"]:
        for r in con.execute("SELECT key FROM proposals WHERE grp=? AND key<>? AND status='pending'",
                             (p["grp"], key)).fetchall():
            store.decide(con, r["key"], "superseded", "", f"Alternative {key} approved.")
    return True, "; ".join(log)


def status():
    con = store.connect()
    for r in con.execute("SELECT status, kind, COUNT(*) n FROM proposals GROUP BY 1,2 ORDER BY 1,2"):
        print(f"{r['status']:<11} {r['kind']:<12} {r['n']}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    {"run": run, "status": status}[cmd]()
