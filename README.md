# Bellhaven → CRM ownership sync

Scrapes Bellhaven Senior Living's website, matches every community to the CRM, and queues
proposed fixes for a human reviewer. Approved fixes are written back through the CRM API.
Nothing writes without approval. Python 3.11; the scraper uses `requests` + BeautifulSoup,
everything else is standard library.

```
pip install -r requirements.txt
python scraper.py           # optional: scrape only, saves data/website_locations.json
python pipeline.py run      # scrape + match + queue (never writes to CRM; safe to re-run)
python pipeline.py status   # queue counts
python app.py               # review app on http://localhost:8765
```
Token: `BH_API_TOKEN` env var, or a git-ignored `.token` file.

| File | Role |
|---|---|
| `scraper.py` | Crawls `/`, `/about`, and every `/communities?page=N`, collects all `/communities/<slug>` links, and parses each detail page (name, street, city, state, zip, care offerings, administrator, phone). |
| `matching.py` | Pure function: (locations, accounts, contacts) → proposals with evidence. |
| `store.py` | SQLite queue + idempotency keys. |
| `pipeline.py` | Runs the pipeline and holds `apply_proposal()`, the only code that writes to the CRM. |
| `app.py` | Review UI (stdlib `http.server`). |
| `.github/workflows/daily-sync.yml`, `crontab.txt` | Daily schedule. |

## Scraping
The directory says "34 communities", but the homepage says "35 communities" and promotes
**Bellhaven Meadows of Findlay** in a banner that is *not* in the directory. So the scraper crawls
links from every page instead of trusting the directory's pagination, and records where it
found each community. If fewer than 10 locations come back, the run aborts, so a broken scrape
can't flag every account as "no longer listed".

## Matching
1. **Normalize** street (Road→rd, Boulevard→blvd, Pk→pike, West→w, …) and name
   (Centre→center, Rehab→rehabilitation, &→and, drop the/of/at).
2. **Strong candidate**: same normalized street and (same city+state or same ZIP), or same
   city+state with name similarity ≥ 0.75. The address is the primary key because names are
   exactly what changes when a facility is sold.
3. **Weak candidate (shown as evidence, never auto-linked)**: same city with a distinctive name
   token but a different street (Union Square), or the same name in another state (Amberly Manor, CO vs OH).
4. **Survivor selection** when several accounts share an address: already under Bellhaven (+3),
   CRM contact equals the website administrator (+3), phone matches (+2), has billing history (+2),
   Active (+1), exact name (+1), plus contacts count. The reason is shown on every duplicate card.
5. Accounts already resolved by an earlier run (`duplicate_of_account` or `chow_current_account`
   set) are excluded from matching, so re-runs converge instead of re-flagging them.

### Classifications
| Kind | Meaning | CRM write on approval |
|---|---|---|
| Confident match | Linked to Bellhaven, nothing to fix | none (info tab) |
| Match – needs fix | Outdated name / ZIP typo / care type / reactivation | PATCH changed fields |
| Match – wrong parent | Listed on Bellhaven's site but parented elsewhere, no billing hold | PATCH `parent_id` (+ name), note appended |
| CHOW | Wrong parent **and** revenue > 0 **and** AR > 0 | POST new account under Bellhaven; PATCH old `chow_current_account` = new id; nothing else on old account touched |
| Duplicate | Another account at the same facility | PATCH `duplicate_of_account` = survivor, `status` = Inactive, note |
| No CRM account yet | On the website, nothing in CRM | POST new account under Bellhaven |
| No longer on website | Under Bellhaven in CRM, not on the site | see below |

**Billing SOP** is evaluated in code (`has_billing_hold`) and the check with actual figures is
printed on every re-parent and CHOW card. A duplicate that carries open AR is never auto-inactivated;
it becomes "Needs review" for billing instead.

**No longer on website.** If another CRM account exists at the same address, the facility changed hands:
- **Bellhaven of Sandusky** has $130k revenue and $5.2k AR, and **Millstone Care of Sandusky** already
  exists at 2715 Columbus Ave. Per the SOP the old account is left as-is and `chow_current_account`
  points to the existing Millstone account (no new account is needed).
- **Alliance** and **Coldwater** have no successor account, so the new owner is unknown. I don't
  guess a parent. They become `Needs Review` with a dated note. I chose not to mark them Inactive,
  because the facility probably still operates and is a sales target under someone else.

## Safety
- **Approval gate**: only `apply_proposal()` writes, and only `/decide` in the app calls it.
- **No blind overwrites**: before writing, each target account is re-read live. If any field we're
  about to change no longer equals what the reviewer saw, the write is refused and the item is
  marked `stale`.
- **Notes are appended**, never replaced.
- **POST isn't retried** automatically (avoids double-creating accounts). GETs retry with backoff.

## Re-run safety (idempotency)
Each proposal's key is `sha1(kind + signature)`. The signature holds only decision content
(account ids, target values), never dates or note text, so the same finding gives the same key every day.
- Key already **approved / rejected / superseded** → skipped forever (a rejection sticks).
- Key **pending** → refreshed with the latest evidence.
- Pending key no longer produced (someone fixed it in the CRM) → `stale`.
- Once applied, the CRM itself no longer produces the finding (e.g. a new account now matches by address).

Tested: two back-to-back runs give 29 new then 0 new; after a rejection, the next run reports `skipped_decided: 1`.

**Alternatives.** For an ambiguous location (Union Square) the pipeline offers two mutually exclusive proposals in a
group. Approving one supersedes the other.

## Schedule
`.github/workflows/daily-sync.yml` runs daily at 11:00 UTC with a concurrency lock. It commits the
SQLite queue back so the next run remembers decisions. In production the queue would live in a
shared Postgres that the review app also reads. `crontab.txt` is the single-host equivalent (flock-protected).

## Judgment calls
- **Name updates** follow the operator's website naming exactly (e.g. "Arbors at Bellhaven Dayton" →
  "The Arbors at Bellhaven - Dayton"), because reps search by the name the facility uses.
- **Ashtabula** CRM street is "PO Box 517" vs website "3156 W Prospect Rd". The field is a *billing*
  address and PO boxes are normal for billing, so I keep it and only surface it as evidence.
- **Kettering**: three accounts at 3313 Wilmington Pike, none under Bellhaven and none with contacts or revenue.
  The survivor is picked by deterministic tie-break (exact street text, then id). Any of the three is defensible.
- **Union Square**: Juniper Point's "Union Square Senior Living" is at 240 Market St, while the website says 118 Union
  Square Dr. Different street, no shared administrator or phone, and Juniper is not one of the acquisitions
  named on /about. Recommend **create new**; the re-parent alternative is there if outside evidence says otherwise.
- **Amberly Manor** (Hudson, OH) is not the CRM's Amberly Manor (Colorado Springs). Create new.
- **Bellhaven of Carlisle, PA** is not Bellhaven of New Carlisle, OH. Create new.

## No LLM in the pipeline
Matching is deterministic and explainable. AI tools were used to write and check the code, not inside it.
