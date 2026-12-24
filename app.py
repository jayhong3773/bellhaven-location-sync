"""Local review app.  python app.py  ->  http://localhost:8765

Each proposal shows its evidence and a field-level diff. Approve = write to CRM via API
(after a live precondition check). Reject = recorded, never re-proposed. Nothing writes
without a click on Approve.
"""
from __future__ import annotations

import html
import json
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import crm
import pipeline
import store

PORT = 8765
KIND_LABEL = {
    "REPARENT": ("Match - wrong parent", "#b45309"), "FIX": ("Match - needs fix", "#a16207"),
    "CHOW": ("CHOW (billing hold)", "#b91c1c"), "NEW": ("No CRM account yet", "#1d4ed8"),
    "DUPLICATE": ("Duplicate", "#6d28d9"), "UNLISTED": ("No longer on website", "#475569"),
    "NEEDS_REVIEW": ("Needs review", "#475569"), "CONFIRMED": ("Confident match", "#15803d"),
}
ORDER = ["CHOW", "REPARENT", "FIX", "DUPLICATE", "NEW", "UNLISTED", "NEEDS_REVIEW", "CONFIRMED"]
e = lambda s: html.escape(str(s if s is not None else ""))

CSS = """
body{font:14px/1.45 system-ui,Segoe UI,sans-serif;margin:0;background:#f6f5f1;color:#1f2937}
header{background:#2E5D50;color:#fff;padding:14px 24px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header h1{font-size:18px;margin:0;font-weight:600} header a{color:#fff}
.wrap{max-width:1100px;margin:0 auto;padding:18px 24px 80px}
.tabs a{display:inline-block;padding:6px 12px;margin:0 6px 6px 0;border-radius:16px;background:#e7e5dc;color:#1f2937;text-decoration:none}
.tabs a.on{background:#2E5D50;color:#fff}
.card{background:#fff;border:1px solid #e2dfd4;border-radius:8px;padding:14px 18px;margin:14px 0}
.card h3{margin:4px 0 8px;font-size:16px}
.badge{display:inline-block;font-size:11px;color:#fff;border-radius:4px;padding:2px 7px;margin-right:6px}
.conf{font-size:11px;color:#6b7280;margin-right:6px} .st{font-size:11px;font-weight:600;text-transform:uppercase}
ul.ev{margin:6px 0 10px 18px;padding:0;color:#374151} ul.ev li{margin:2px 0}
table.diff{border-collapse:collapse;width:100%;margin:6px 0 10px;font-size:13px}
table.diff td,table.diff th{border:1px solid #e5e7eb;padding:4px 8px;text-align:left;vertical-align:top}
table.diff th{background:#f3f4f6;font-weight:600} td.old{color:#b91c1c;text-decoration:line-through} td.new{color:#15803d}
form.d{display:flex;gap:8px;align-items:center;flex-wrap:wrap} form.d input[type=text]{flex:1;min-width:240px;padding:6px}
button{padding:6px 14px;border-radius:6px;border:0;cursor:pointer;font-weight:600}
.ap{background:#15803d;color:#fff} .rj{background:#e5e7eb} .run{background:#C9A227;color:#1f2937}
.flash{padding:10px 14px;border-radius:6px;margin:10px 0;background:#ecfdf5;border:1px solid #a7f3d0}
.flash.err{background:#fef2f2;border-color:#fecaca} .muted{color:#6b7280;font-size:12px}
.grp{font-size:12px;color:#92400e;background:#fffbeb;border:1px solid #fde68a;padding:4px 8px;border-radius:4px;display:inline-block;margin-bottom:6px}
"""


def render_actions(actions, names):
    out = []
    for a in actions:
        if a["op"] == "create":
            out.append("<div><b>Create new account</b></div><table class=diff><tr><th>Field</th><th>Value</th></tr>")
            out += [f"<tr><td>{e(k)}</td><td class=new>{e((names.get(v, '') + ' ' + v).strip() if k == 'parent_id' else v)}</td></tr>"
                    for k, v in a["set"].items()]
            out.append("</table>")
        else:
            aid = a["account_id"]
            out.append(f"<div><b>Update</b> <a href='{e(crm.browser_url(aid))}' target=_blank>{e(names.get(aid, aid))}</a> "
                       f"<span class=muted>{e(aid)}</span></div>")
            out.append("<table class=diff><tr><th>Field</th><th>Current</th><th>Proposed</th></tr>")
            for k, v in a["set"].items():
                old = a.get("before", {}).get(k, "")
                if k in ("parent_id", "duplicate_of_account", "chow_current_account"):
                    old = f"{names.get(old, '')} {old}".strip() if old else ""
                    v = "(the new account created above)" if v == "$new" else f"{names.get(v, '')} {v}"
                out.append(f"<tr><td>{e(k)}</td><td class=old>{e(old) or '<i>empty</i>'}</td><td class=new>{e(v)}</td></tr>")
            out.append("</table>")
    return "".join(out)


def page(qs, flash=""):
    con = store.connect()
    status = qs.get("status", ["pending"])[0]
    kind = qs.get("kind", [""])[0]
    rows = con.execute("SELECT * FROM proposals").fetchall()
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    try:
        names = {a["account_id"]: a["name"] for a in crm.list_accounts()}
    except Exception:
        names = {}
    sel = [r for r in rows if r["status"] == status and (not kind or r["kind"] == kind)]
    sel.sort(key=lambda r: (ORDER.index(r["kind"]) if r["kind"] in ORDER else 99, r["grp"] or "", r["title"]))
    last = con.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()

    def tab(s, label):
        return (f"<a class='{'on' if s == status else ''}' href='/?status={s}'>{label} "
                f"({counts.get(s, 0)})</a>")
    kinds_here = sorted({r["kind"] for r in rows if r["status"] == status},
                        key=lambda k: ORDER.index(k) if k in ORDER else 99)
    ktabs = "".join(f"<a class='{'on' if k == kind else ''}' href='/?status={status}&kind={k}'>"
                    f"{e(KIND_LABEL.get(k, (k,))[0])}</a>" for k in kinds_here)

    cards = []
    for r in sel:
        lab, col = KIND_LABEL.get(r["kind"], (r["kind"], "#555"))
        ev = "".join(f"<li>{e(x)}</li>" for x in json.loads(r["evidence"]))
        acts = render_actions(json.loads(r["actions"]), names)
        links = f"<a href='{e(r['url'])}' target=_blank>website listing</a>" if r["url"] else ""
        grp = (f"<div class=grp>Alternatives for the same location: approving one supersedes the others "
               f"({e(r['grp'])})</div>") if r["grp"] else ""
        form = ""
        if r["status"] == "pending":
            form = (f"<form class=d method=post action='/decide'><input type=hidden name=key value='{r['key']}'>"
                    f"<input type=hidden name=back value='{e(urllib.parse.urlencode({'status': status, 'kind': kind}))}'>"
                    f"<input type=text name=comment placeholder='Reviewer comment (optional)'>"
                    f"<button class=ap name=decision value=approve>Approve &amp; write to CRM</button>"
                    f"<button class=rj name=decision value=reject>Reject</button></form>")
        meta = ""
        if r["decided_at"] or r["result"]:
            meta = (f"<div class=muted>Decided {e(r['decided_at'])} {('- ' + e(r['reviewer_comment'])) if r['reviewer_comment'] else ''}"
                    f"<br>Result: {e(r['result'])}</div>")
        cards.append(f"<div class=card id='{r['key']}'>{grp}<span class=badge style='background:{col}'>{e(lab)}</span>"
                     f"<span class=conf>confidence: {e(r['confidence'])}</span><span class=st>{e(r['status'])}</span>"
                     f"<h3>{e(r['title'])}</h3><ul class=ev>{ev}</ul>{acts}<div class=muted>{links} "
                     f"&middot; key {r['key']} &middot; first seen {e(r['first_seen'])}</div>{form}{meta}</div>")

    runinfo = (f"Last run {e(last['started'])}: {last['locations']} website locations, {last['accounts']} CRM accounts, "
               f"{last['new_pending']} new, {last['refreshed']} refreshed, {last['skipped_decided']} already decided (skipped), "
               f"{last['staled']} staled") if last else "No runs yet."
    fl = ""
    if flash:
        ok, msg = flash.split("|", 1)
        fl = f"<div class='flash {'' if ok == '1' else 'err'}'>{e(msg)}</div>"
    return f"""<!doctype html><html><head><meta charset=utf-8><title>Bellhaven CRM review</title>
<style>{CSS}</style></head><body><header><h1>Bellhaven &rarr; CRM review queue</h1>
<a href='{e(crm.browser_url('').rstrip('/'))}' target=_blank>Open CRM browser</a>
<form method=post action='/run' style='margin-left:auto'><button class=run>Run pipeline now</button></form></header>
<div class=wrap><div class=muted>{runinfo}</div>{fl}
<div class=tabs style='margin-top:10px'>{tab('pending','Pending')}{tab('approved','Approved')}{tab('rejected','Rejected')}
{tab('superseded','Superseded')}{tab('stale','Stale')}{tab('failed','Failed')}{tab('info','Confident matches')}</div>
<div class=tabs>{ktabs}</div>
{''.join(cards) or '<p>Nothing here.</p>'}</div></body></html>"""


class H(BaseHTTPRequestHandler):
    def _send(self, body, code=200, ctype="text/html; charset=utf-8"):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path != "/":
            return self._send("not found", 404, "text/plain")
        qs = urllib.parse.parse_qs(u.query)
        self._send(page(qs, qs.get("flash", [""])[0]))

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
        try:
            if self.path == "/run":
                s = pipeline.run()
                return self._redirect("/?" + urllib.parse.urlencode({"flash": f"1|Pipeline run complete: {s}"}))
            if self.path == "/decide":
                con = store.connect()
                key, comment = form["key"], form.get("comment", "")
                if form.get("decision") == "approve":
                    ok, msg = pipeline.apply_proposal(con, key, comment)
                    flash = f"{1 if ok else 0}|{'Applied' if ok else 'Not applied'} ({key}): {msg}"
                else:
                    p = store.get(con, key)
                    if p and p["status"] == "pending":
                        store.decide(con, key, "rejected", comment, "Rejected by reviewer; no CRM write.")
                    flash = f"1|Rejected {key}. It will not be re-proposed."
                back = form.get("back", "")
                return self._redirect(f"/?{back}&" + urllib.parse.urlencode({"flash": flash}))
        except Exception as ex:
            traceback.print_exc()
            return self._redirect("/?" + urllib.parse.urlencode({"flash": f"0|Error: {ex}"}))
        self._send("not found", 404, "text/plain")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"Review app on http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
