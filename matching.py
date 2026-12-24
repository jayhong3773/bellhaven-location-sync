"""Match website locations to CRM accounts and turn the differences into proposals.

Pure functions: (website locations, CRM accounts, CRM contacts) -> list of proposals.
No I/O here, so the logic is easy to test and re-run.

A proposal is a dict:
  kind        FIX | REPARENT | CHOW | NEW | DUPLICATE | UNLISTED | NEEDS_REVIEW | CONFIRMED (info only)
  title, subject (website slug or account id), evidence [str], confidence
  actions     ordered list of {op: patch|create, account_id?, before?, set}
              "$new" in a patch value is replaced by the id of the account created earlier
  signature   the decision-relevant content; hashed into the idempotency key
  group       proposals sharing a group are alternatives (approving one supersedes the rest)
"""
from __future__ import annotations

import re
from datetime import date

CARE_MAP = {
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "assisted living": "Assisted Living",
    "independent living": "Independent Living",
}

STREET_ABBR = {
    "road": "rd", "street": "st", "avenue": "ave", "av": "ave", "boulevard": "blvd",
    "drive": "dr", "lane": "ln", "court": "ct", "pk": "pike", "pke": "pike", "parkway": "pkwy",
    "highway": "hwy", "place": "pl", "circle": "cir", "terrace": "ter",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
}
NAME_SYN = {"centre": "center", "rehab": "rehabilitation", "healthcare": "health care",
            "&": "and", "senior": "", "the": "", "of": "", "at": ""}
GENERIC_NAME_WORDS = {"bellhaven", "and", "care", "center", "health", "senior", "living", "manor",
                      "village", "gardens", "estates", "commons", "place", "nursing",
                      "rehabilitation", "assisted", "campus", "home", "retirement", "community"}


def norm_street(s: str) -> str:
    toks = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return " ".join(STREET_ABBR.get(t, t) for t in toks)


def norm_name(s: str) -> str:
    s = (s or "").lower().replace("&", " & ")
    toks = re.sub(r"[^a-z0-9& ]", " ", s).split()
    out = []
    for t in toks:
        t = NAME_SYN.get(t, t)
        if t:
            out += t.split()
    return " ".join(out)


def name_sim(a: str, b: str) -> float:
    A, B = set(norm_name(a).split()), set(norm_name(b).split())
    return len(A & B) / max(1, len(A | B))


def distinctive(name: str) -> set[str]:
    return set(norm_name(name).split()) - GENERIC_NAME_WORDS


def is_po_box(street: str) -> bool:
    return bool(re.match(r"^\s*p\.?\s*o\.?\s*box\b", (street or "").lower()))


def money(x) -> str:
    return f"${x:,.0f}"


def has_billing_hold(acct: dict) -> bool:
    """SOP: revenue history AND outstanding AR > 0 => old account must be preserved (CHOW)."""
    return (acct.get("lifetime_revenue") or 0) > 0 and (acct.get("outstanding_ar") or 0) > 0


def sop_line(acct: dict) -> str:
    return (f"Billing SOP check: lifetime_revenue={money(acct.get('lifetime_revenue') or 0)}, "
            f"outstanding_ar={money(acct.get('outstanding_ar') or 0)} -> "
            + ("revenue AND open AR: preserve old account, use CHOW"
               if has_billing_hold(acct) else "no billing hold: re-parent in place"))


def append_note(existing: str, line: str) -> str:
    return f"{existing.rstrip()}\n{line}" if (existing or "").strip() else line


def website_care_types(loc: dict) -> list[str]:
    out = []
    for c in loc["care_offerings"]:
        m = CARE_MAP.get(c.lower())
        if m and m not in out:
            out.append(m)
    return out


def build_proposals(locs: list[dict], accounts: list[dict], contacts: list[dict],
                    bellhaven_parent_name: str, today: str | None = None) -> list[dict]:
    today = today or date.today().isoformat()
    by_id = {a["account_id"]: a for a in accounts}
    parents = [a for a in accounts if a["name"].endswith("(Parent Account)")]
    bh = next(a for a in parents if a["name"] == bellhaven_parent_name)
    BH = bh["account_id"]
    parent_ids = {p["account_id"] for p in parents}

    contacts_by_acct: dict[str, list[dict]] = {}
    for c in contacts:
        contacts_by_acct.setdefault(c["account_id"], []).append(c)

    # Facilities we can match against. Accounts already resolved by an earlier run
    # (marked duplicate, or CHOW'd to a newer account) are not live candidates.
    facilities = [a for a in accounts
                  if a["account_id"] not in parent_ids
                  and not a.get("duplicate_of_account")
                  and not a.get("chow_current_account")]

    proposals: list[dict] = []
    matched_ids: set[str] = set()

    for loc in locs:
        wcare = website_care_types(loc)
        lstreet = norm_street(loc["street"])
        strong, weak = [], []
        for a in facilities:
            same_city = (a["billing_city"] or "").lower() == loc["city"].lower() and a["billing_state"] == loc["state"]
            same_street = lstreet and norm_street(a["billing_street"]) == lstreet
            ns = name_sim(a["name"], loc["name"])
            if same_street and (same_city or a["billing_zip"] == loc["zip"]):
                strong.append((a, "address"))
            elif same_city and ns >= 0.75:
                strong.append((a, "name+city"))
            elif same_city and distinctive(a["name"]) & distinctive(loc["name"]):
                weak.append((a, "shares name token in same city, different street"))
            elif ns >= 0.99:
                weak.append((a, f"same name but located in {a['billing_city']}, {a['billing_state']}"))

        site_ev = (f"Website: '{loc['name']}', {loc['street']}, {loc['city']}, {loc['state']} {loc['zip']}; "
                   f"care: {', '.join(loc['care_offerings'])}; admin {loc['administrator']}, {loc['phone']} "
                   f"(found via {loc['found_on']})")

        if not strong:
            proposals += _new_location(loc, weak, BH, by_id, contacts_by_acct, site_ev, wcare, today)
            continue

        # --- pick the surviving account among the strong candidates ---
        def score(a, how):
            cs = contacts_by_acct.get(a["account_id"], [])
            s, why = 0.0, []
            if a["parent_id"] == BH: s += 3; why.append("already under Bellhaven")
            if any(c["name"] == loc["administrator"] for c in cs): s += 3; why.append("CRM contact = website administrator")
            if a["phone"] and a["phone"] == loc["phone"]: s += 2; why.append("phone matches website")
            if (a.get("lifetime_revenue") or 0) > 0: s += 2; why.append("has billing history")
            if a["status"] == "Active": s += 1
            if a["name"] == loc["name"]: s += 1; why.append("exact name")
            if a["billing_street"] == loc["street"]: s += 0.5; why.append("exact street text")
            s += 0.2 * len(cs)
            return s, why
        ranked = sorted(strong, key=lambda t: (-score(*t)[0], t[0]["account_id"]))
        surv, surv_how = ranked[0]
        s_score, s_why = score(surv, surv_how)
        matched_ids.update(a["account_id"] for a, _ in strong)

        ev_common = [site_ev,
                     f"CRM: '{surv['name']}' ({surv['account_id']}), parent '{surv['parent_name'] or '(none)'}', "
                     f"{surv['billing_street']}, {surv['billing_city']}, {surv['billing_state']} {surv['billing_zip']}, "
                     f"care_type {surv['care_type']}, status {surv['status']}",
                     f"Matched on {surv_how}" + (f"; corroboration: {', '.join(s_why)}" if s_why else "")]

        # --- survivor fixes ---
        if surv["parent_id"] != BH and has_billing_hold(surv):
            proposals.append(_chow(loc, surv, BH, ev_common, wcare, today))
        else:
            fixes, reasons = {}, []
            if surv["parent_id"] != BH:
                fixes["parent_id"] = BH
                reasons.append(f"Parent '{surv['parent_name'] or '(none)'}' -> Bellhaven: listed on Bellhaven's site. "
                               + sop_line(surv))
            if surv["name"] != loc["name"]:
                fixes["name"] = loc["name"]
                reasons.append(f"Name '{surv['name']}' -> '{loc['name']}' (name on operator website)")
            if surv["billing_zip"] != loc["zip"] and norm_street(surv["billing_street"]) == lstreet:
                fixes["billing_zip"] = loc["zip"]
                reasons.append(f"ZIP {surv['billing_zip']} -> {loc['zip']} (same street, website ZIP differs; likely typo)")
            if norm_street(surv["billing_street"]) != lstreet:
                if is_po_box(surv["billing_street"]):
                    ev_common.append(f"Note: CRM street is a PO box ('{surv['billing_street']}'), website shows "
                                     f"'{loc['street']}'. Billing addresses may legitimately be PO boxes, so not changed.")
                else:
                    fixes["billing_street"] = loc["street"]
                    reasons.append(f"Street '{surv['billing_street']}' -> '{loc['street']}'")
            if wcare and surv["care_type"] not in wcare:
                fixes["care_type"] = wcare[0]
                reasons.append(f"care_type '{surv['care_type']}' -> '{wcare[0]}' (website offers {', '.join(loc['care_offerings'])})")
            if surv["status"] != "Active":
                fixes["status"] = "Active"
                reasons.append(f"status {surv['status']} -> Active (currently listed on website)")
            if fixes:
                kind = "REPARENT" if "parent_id" in fixes else "FIX"
                if "parent_id" in fixes:
                    fixes["note"] = append_note(surv["note"], f"[{today}] Re-parented to Bellhaven Senior Living "
                                                f"from {surv['parent_name'] or 'no parent'} (Bellhaven website sync).")
                proposals.append({
                    "kind": kind, "subject": loc["slug"],
                    "title": f"{'Re-parent' if kind == 'REPARENT' else 'Update'} '{surv['name']}'"
                             + (f" -> '{loc['name']}'" if 'name' in fixes else ""),
                    "confidence": "high" if s_score >= 3 or surv_how == "address" else "medium",
                    "evidence": ev_common + reasons,
                    "actions": [{"op": "patch", "account_id": surv["account_id"],
                                 "before": {k: surv[k] for k in fixes}, "set": fixes}],
                    "signature": {"account": surv["account_id"],
                                  "set": {k: v for k, v in fixes.items() if k != "note"}},
                    "url": loc["url"],
                })
            else:
                proposals.append({
                    "kind": "CONFIRMED", "subject": loc["slug"],
                    "title": f"Confirmed: '{surv['name']}' is correctly linked to Bellhaven",
                    "confidence": "high", "evidence": ev_common, "actions": [],
                    "signature": {"account": surv["account_id"]}, "url": loc["url"],
                })

        # --- the other strong candidates are duplicates of the survivor ---
        for dup, how in ranked[1:]:
            ev = [site_ev,
                  f"Survivor: '{surv['name']}' ({surv['account_id']}), parent '{surv['parent_name'] or '(none)'}', "
                  f"chosen because: {', '.join(s_why) or 'deterministic tie-break'}",
                  f"Duplicate: '{dup['name']}' ({dup['account_id']}), parent '{dup['parent_name'] or '(none)'}', "
                  f"{dup['billing_street']}, {dup['billing_city']} {dup['billing_zip']}; matched on {how}",
                  f"Duplicate has {len(contacts_by_acct.get(dup['account_id'], []))} contact(s), "
                  f"revenue {money(dup.get('lifetime_revenue') or 0)}, AR {money(dup.get('outstanding_ar') or 0)}"]
            if (dup.get("outstanding_ar") or 0) > 0:
                ev.append("Duplicate carries open AR: not auto-inactivating; flag for billing review instead.")
                fx = {"status": "Needs Review",
                      "note": append_note(dup["note"], f"[{today}] Possible duplicate of {surv['account_id']} "
                                          f"({loc['name']}) but has open AR; billing to confirm before merge.")}
                kind = "NEEDS_REVIEW"
            else:
                fx = {"duplicate_of_account": surv["account_id"], "status": "Inactive",
                      "note": append_note(dup["note"], f"[{today}] Duplicate of {surv['account_id']} "
                                          f"({loc['name']}, {loc['street']}, {loc['city']}). Inactivated by Bellhaven website sync.")}
                kind = "DUPLICATE"
            proposals.append({
                "kind": kind, "subject": dup["account_id"],
                "title": f"Duplicate: '{dup['name']}' -> keep '{surv['name']}'",
                "confidence": "high" if how == "address" else "medium",
                "evidence": ev,
                "actions": [{"op": "patch", "account_id": dup["account_id"],
                             "before": {k: dup[k] for k in fx}, "set": fx}],
                "signature": {"account": dup["account_id"],
                              "set": {k: v for k, v in fx.items() if k != "note"}},
                "url": loc["url"],
            })

    # --- Bellhaven children in CRM that the website no longer lists ---
    for a in facilities:
        if a["parent_id"] != BH or a["account_id"] in matched_ids:
            continue
        proposals.append(_unlisted(a, facilities, by_id, contacts_by_acct, today))

    for p in proposals:
        p.setdefault("group", None)
    return proposals


def _new_fields(loc, BH, wcare, note):
    return {"name": loc["name"], "parent_id": BH, "billing_street": loc["street"],
            "billing_city": loc["city"], "billing_state": loc["state"], "billing_zip": loc["zip"],
            "care_type": wcare[0] if wcare else "", "phone": loc["phone"], "status": "Active",
            "note": note}


def _chow(loc, old, BH, ev_common, wcare, today):
    new = _new_fields(loc, BH, wcare,
                      f"[{today}] Created by Bellhaven website sync (CHOW). Prior account {old['account_id']} "
                      f"under {old['parent_name'] or 'no parent'} retained for billing "
                      f"(revenue {money(old['lifetime_revenue'])}, open AR {money(old['outstanding_ar'])}).")
    return {
        "kind": "CHOW", "subject": loc["slug"],
        "title": f"CHOW: '{old['name']}' ({old['parent_name']}) -> new account under Bellhaven",
        "confidence": "high",
        "evidence": ev_common + [sop_line(old),
                                 "Old account is left exactly as-is except chow_current_account -> new account.",
                                 f"New account: {new['name']}, {new['billing_street']}, {new['billing_city']}, "
                                 f"{new['billing_state']} {new['billing_zip']}, {new['care_type']}"],
        "actions": [{"op": "create", "set": new},
                    {"op": "patch", "account_id": old["account_id"],
                     "before": {"chow_current_account": old["chow_current_account"]},
                     "set": {"chow_current_account": "$new"}}],
        "signature": {"chow_from": old["account_id"], "name": loc["name"], "street": loc["street"]},
        "url": loc["url"],
    }


def _new_location(loc, weak, BH, by_id, contacts_by_acct, site_ev, wcare, today):
    ev = [site_ev, "No CRM account at this address, and no same-city account with a matching name."]
    same_city_alts = []
    for a, why in weak:
        cs = contacts_by_acct.get(a["account_id"], [])
        admin_match = any(c["name"] == loc["administrator"] for c in cs)
        ev.append(f"Near miss: '{a['name']}' ({a['account_id']}, {a['parent_name'] or 'no parent'}, "
                  f"{a['billing_street']}, {a['billing_city']}, {a['billing_state']}): {why}; "
                  f"administrator match: {'yes' if admin_match else 'no'}; phone match: "
                  f"{'yes' if a['phone'] == loc['phone'] else 'no'}")
        if a["billing_city"].lower() == loc["city"].lower() and a["billing_state"] == loc["state"]:
            same_city_alts.append(a)
    group = f"new:{loc['slug']}" if same_city_alts else None
    out = [{
        "kind": "NEW", "subject": loc["slug"],
        "title": f"New location: create '{loc['name']}' under Bellhaven",
        "confidence": "medium" if same_city_alts else "high",
        "evidence": ev + ([f"Recommended: different street address and no shared contact/phone, so treat "
                           f"as a separate facility. Alternative proposal(s) offered if you know otherwise."]
                          if same_city_alts else []),
        "actions": [{"op": "create", "set": _new_fields(
            loc, BH, wcare, f"[{today}] Created by Bellhaven website sync from {loc['url']}")}],
        "signature": {"create": loc["slug"], "street": loc["street"], "zip": loc["zip"]},
        "url": loc["url"], "group": group,
    }]
    for a in same_city_alts:
        fx = {"parent_id": BH, "name": loc["name"], "billing_street": loc["street"], "billing_zip": loc["zip"]}
        if has_billing_hold(a):
            continue  # would need CHOW; keep alternatives simple and let the reviewer escalate
        fx["note"] = append_note(a["note"], f"[{today}] Linked to Bellhaven website listing {loc['url']} "
                                 f"(rebrand + address update) by reviewer decision.")
        out.append({
            "kind": "REPARENT", "subject": loc["slug"],
            "title": f"Alternative: '{a['name']}' is actually '{loc['name']}' (re-parent + rename + new address)",
            "confidence": "low",
            "evidence": ev + [sop_line(a), "Only choose this if you have outside evidence the facility moved/rebranded."],
            "actions": [{"op": "patch", "account_id": a["account_id"],
                         "before": {k: a[k] for k in fx}, "set": fx}],
            "signature": {"account": a["account_id"], "alt_for": loc["slug"]},
            "url": loc["url"], "group": group,
        })
    return out


def _unlisted(a, facilities, by_id, contacts_by_acct, today):
    st = norm_street(a["billing_street"])
    successors = [b for b in facilities if b["account_id"] != a["account_id"] and st
                  and norm_street(b["billing_street"]) == st
                  and b["billing_city"].lower() == a["billing_city"].lower()]
    ev = [f"CRM: '{a['name']}' ({a['account_id']}) is under Bellhaven at {a['billing_street']}, "
          f"{a['billing_city']}, {a['billing_state']} {a['billing_zip']}",
          "Not listed anywhere on the Bellhaven website (directory pages + homepage + about page crawled).",
          sop_line(a)]
    if successors:
        succ = successors[0]
        ev.append(f"Another CRM account at the same address: '{succ['name']}' ({succ['account_id']}) under "
                  f"{succ['parent_name'] or 'no parent'}, so the facility appears to have changed ownership.")
        if has_billing_hold(a):
            return {"kind": "CHOW", "subject": a["account_id"],
                    "title": f"Sold: '{a['name']}' -> CHOW link to '{succ['name']}' ({succ['parent_name']})",
                    "confidence": "high",
                    "evidence": ev + ["Account has revenue and open AR, so it stays exactly as-is; only "
                                      "chow_current_account is set to the new owner's account (already exists, "
                                      "so no new account is created)."],
                    "actions": [{"op": "patch", "account_id": a["account_id"],
                                 "before": {"chow_current_account": a["chow_current_account"]},
                                 "set": {"chow_current_account": succ["account_id"]}}],
                    "signature": {"chow_from": a["account_id"], "to": succ["account_id"]}, "url": ""}
        fx = {"duplicate_of_account": succ["account_id"], "status": "Inactive",
              "note": append_note(a["note"], f"[{today}] No longer a Bellhaven community; facility now tracked "
                                  f"as {succ['account_id']} ({succ['parent_name']}).")}
        return {"kind": "DUPLICATE", "subject": a["account_id"],
                "title": f"Sold: '{a['name']}' duplicates new-owner account '{succ['name']}'",
                "confidence": "medium", "evidence": ev,
                "actions": [{"op": "patch", "account_id": a["account_id"],
                             "before": {k: a[k] for k in fx}, "set": fx}],
                "signature": {"account": a["account_id"], "dup_of": succ["account_id"]}, "url": ""}
    fx = {"status": "Needs Review",
          "note": append_note(a["note"], f"[{today}] Not listed on Bellhaven website; new owner unknown. "
                              f"Verify ownership before outreach (Bellhaven website sync).")}
    return {"kind": "UNLISTED", "subject": a["account_id"],
            "title": f"No longer on website: '{a['name']}' -> Needs Review",
            "confidence": "medium",
            "evidence": ev + ["No other CRM account at this address, so the new owner is unknown. Parent is "
                              "left unchanged (no evidence of who owns it now); status flags it for sales ops."],
            "actions": [{"op": "patch", "account_id": a["account_id"],
                         "before": {k: a[k] for k in fx}, "set": fx}],
            "signature": {"account": a["account_id"], "set": {"status": "Needs Review"}}, "url": ""}
