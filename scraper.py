"""
Step 1 - Scraper
Pulls every Bellhaven community from the public website and saves it to
data/website_locations.json.

How it works:
  1. Crawl the homepage, /about, and every directory page (/communities?page=N).
     We crawl the homepage too, because a brand-new community can be
     featured there before it shows up in the directory (Findlay does this).
  2. Collect every link that looks like /communities/<slug>.
  3. Open each community page and read the detail block:
     name, address, city, state, zip, care offerings, administrator, phone.

Run:  python scraper.py
"""
import json
import re
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://analyst-assessment-production.up.railway.app"
OUT_FILE = Path(__file__).parent / "data" / "website_locations.json"


def get_soup(path):
    resp = requests.get(urljoin(BASE_URL, path), timeout=30)
    resp.raise_for_status()
    return BeautifulSoup(resp.text, "html.parser")


def find_community_links():
    """Crawl homepage + about + directory pages.
    Returns {community path: page it was first found on}."""
    to_visit = ["/", "/about", "/communities"]
    visited = set()
    community_paths = {}

    while to_visit:
        path = to_visit.pop(0)
        if path in visited:
            continue
        visited.add(path)
        soup = get_soup(path)

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if re.fullmatch(r"/communities/[\w-]+", href):
                community_paths.setdefault(href, path)
            # follow pagination links like /communities?page=2
            elif re.fullmatch(r"/communities\?page=\d+", href) and href not in visited:
                to_visit.append(href)

    return dict(sorted(community_paths.items()))


def parse_address(dd):
    """
    Address block looks like:  "1800 N Blanchard St<br>Findlay, OH 45840"
    Split on the <br>: first line is the street, second is "City, ST ZIP".
    """
    lines = [s.strip() for s in dd.get_text("\n").split("\n") if s.strip()]
    street = lines[0] if lines else ""
    city = state = zip_code = ""
    if len(lines) > 1:
        m = re.match(r"^(.*),\s*([A-Z]{2})\s+(\d{5})", lines[1])
        if m:
            city, state, zip_code = m.groups()
    return street, city, state, zip_code


def scrape_community(path):
    soup = get_soup(path)
    details = {}
    for dt in soup.select("dl.detail dt"):
        details[dt.get_text(strip=True)] = dt.find_next_sibling("dd")

    street, city, state, zip_code = parse_address(details["Address"]) if "Address" in details else ("", "", "", "")
    care = [b.get_text(strip=True) for b in details["Care Offerings"].select(".badge")] if "Care Offerings" in details else []

    return {
        "slug": path.rsplit("/", 1)[-1],
        "url": urljoin(BASE_URL, path),
        "name": soup.find("h1").get_text(strip=True),
        "street": street,
        "city": city,
        "state": state,
        "zip": zip_code,
        "care_offerings": care,
        # administrator is matched against CRM contacts as evidence (and to pick duplicate survivors)
        "administrator": details["Administrator"].get_text(strip=True) if "Administrator" in details else "",
        "phone": details["Phone"].get_text(strip=True) if "Phone" in details else "",
    }


def scrape():
    """Used by pipeline.py: returns the list of location dicts."""
    paths = find_community_links()
    locations = []
    for path, found_on in paths.items():
        loc = scrape_community(path)
        loc["found_on"] = found_on  # e.g. "/" for Findlay, which is only on the homepage
        locations.append(loc)
    return locations


def main():
    locations = scrape()
    print(f"Found {len(locations)} community pages")

    OUT_FILE.parent.mkdir(exist_ok=True)
    OUT_FILE.write_text(json.dumps(locations, indent=2), encoding="utf-8")
    print(f"Saved {len(locations)} locations to {OUT_FILE}")

    # quick sanity check: anything missing an address part?
    for loc in locations:
        if not (loc["street"] and loc["city"] and loc["state"] and loc["zip"]):
            print("  WARNING incomplete address:", loc["name"])


if __name__ == "__main__":
    main()