#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from bs4.element import NavigableString

BASE_URL = "https://projectkorra.com"
LISTING_URL = f"{BASE_URL}/forum/resources/"
RESOURCE_PATH = re.compile(r"^/forum/resources/[^/?#]+\.\d+/?$")
DATE_PATTERN = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},\s+\d{4}"
SCRAPED_FIELDS = (
    "name", "author", "category", "last_update", "latest_version",
    "download_url", "source_url",
)


def clean_url(href: str) -> str:
    parsed = urlparse(urljoin(BASE_URL, href))
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", "", ""))


def resource_id(url: str) -> str | None:
    match = re.search(r"\.(\d+)$", urlparse(url).path.rstrip("/"))
    return match.group(1) if match else None


def normalized_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[^a-z0-9]+", "", value)


def listing_page_count(soup: BeautifulSoup) -> int:
    """Find the last visible pagination page, including XenForo's last-page link."""
    page_numbers = [1]
    for anchor in soup.select('a[href*="page="]'):
        query = parse_qs(urlparse(anchor.get("href", "")).query)
        for value in query.get("page", []):
            if value.isdigit():
                page_numbers.append(int(value))
    return max(page_numbers)


def resource_links(soup: BeautifulSoup) -> list[str]:
    found: dict[str, str] = {}
    for anchor in soup.select("a[href]"):
        href = urlparse(anchor["href"]).path
        if RESOURCE_PATH.match(href):
            url = clean_url(anchor["href"])
            found[resource_id(url) or url] = url
    return list(found.values())


def listing_card(anchor):
    candidate = anchor
    for _ in range(10):
        candidate = candidate.parent
        if candidate is None:
            break
        text = candidate.get_text(" ", strip=True)
        if "Downloads" in text and re.search(r"Updated\s+" + DATE_PATTERN, text):
            return candidate
    return anchor.parent


def parse_card(anchor, url: str) -> dict | None:
    card = listing_card(anchor)
    text = card.get_text(" ", strip=True)
    updated = re.search(r"Updated\s+(" + DATE_PATTERN + r")", text)
    if not updated:
        return None

    links = [a for a in card.select("a[href]") if clean_url(a["href"]) == url]
    title_anchor = max(links, key=lambda a: len(a.get_text(" ", strip=True)), default=anchor)
    name = title_anchor.get_text(" ", strip=True)
    if not name or name.casefold() == "resource icon":
        name = next((a.get_text(" ", strip=True) for a in links
                     if a.get_text(" ", strip=True).casefold() != "resource icon"), "")
    if not name:
        return None

    author_link = card.select_one('a[href*="/members/"]')
    author = author_link.get_text(" ", strip=True) if author_link else ""

    version = ""
    for link in links:
        sibling = link.next_sibling
        if isinstance(sibling, NavigableString) and sibling.strip():
            candidate = sibling.strip().strip(" |")
            if candidate and candidate != name:
                version = candidate

    categories = [
        a.get_text(" ", strip=True)
        for a in card.select('a[href*="/resources/categories/"]')
        if a.get_text(" ", strip=True)
    ]
    source_url = url.rstrip("/")
    return {
        "name": name,
        "author": author,
        "category": " / ".join(dict.fromkeys(categories)),
        "last_update": updated.group(1),
        "latest_version": version,
        "download_url": source_url + "/download",
        "source_url": source_url,
        "min_mc_version": "",
        "max_mc_version": "",
        "min_pk_version": "",
        "max_pk_version": "",
        "abilities": [],
    }


def fetch_listing_pages(session: requests.Session, delay: float, page_limit: int | None = None) -> list[dict]:
    response = session.get(LISTING_URL, timeout=30)
    response.raise_for_status()
    first_soup = BeautifulSoup(response.text, "html.parser")
    last_page = listing_page_count(first_soup)
    if page_limit is not None:
        last_page = min(last_page, page_limit)

    results: dict[str, dict] = {}
    page = 1
    while page <= last_page:
        if page == 1:
            soup = first_soup
        else:
            response = session.get(f"{LISTING_URL}?page={page}", timeout=30)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            discovered_last = listing_page_count(soup)
            if page_limit is None:
                last_page = max(last_page, discovered_last)

        anchors = soup.select("a[href]")
        for url in resource_links(soup):
            anchor = next((a for a in anchors if clean_url(a["href"]) == url), None)
            if anchor is None:
                continue
            item = parse_card(anchor, url)
            if item:
                results[url] = item
        if page < last_page and delay:
            time.sleep(delay)
        page += 1

    return sorted(results.values(), key=lambda item: item["last_update"], reverse=True)


def entry_resource_id(entry: dict) -> str | None:
    for field in ("source_url", "download_url"):
        value = entry.get(field)
        if value:
            found = resource_id(clean_url(value).removesuffix("/download"))
            if found:
                return found
    return None


def reconcile(existing: list[dict], scraped: list[dict]) -> tuple[list[dict], dict]:
    existing_by_id: dict[str, list[int]] = defaultdict(list)
    existing_by_name: dict[str, list[int]] = defaultdict(list)
    for index, entry in enumerate(existing):
        rid = entry_resource_id(entry)
        if rid:
            existing_by_id[rid].append(index)
        key = normalized_name(str(entry.get("name", "")))
        if key:
            existing_by_name[key].append(index)

    merged = [dict(item) for item in existing]
    matched_existing: set[int] = set()
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    ambiguous: list[dict] = []

    for item in scraped:
        rid = entry_resource_id(item)
        candidates = existing_by_id.get(rid, []) if rid else []
        if len(candidates) > 1:
            ambiguous.append({"resource": item["name"], "resource_id": rid,
                              "reason": "duplicate resource ID in existing catalog"})
            continue
        if not candidates:
            name_candidates = existing_by_name.get(normalized_name(item["name"]), [])
            # Name fallback is allowed only when unique on both sides and the
            # existing entry has no conflicting forum resource ID.
            if len(name_candidates) == 1 and len([x for x in scraped if normalized_name(x["name"]) == normalized_name(item["name"])]) == 1:
                idx = name_candidates[0]
                old_id = entry_resource_id(existing[idx])
                if old_id is None or old_id == rid:
                    candidates = [idx]

        if not candidates:
            merged.append(dict(item))
            added.append(item["name"])
            continue

        index = candidates[0]
        matched_existing.add(index)
        target = merged[index]
        changed = False
        for field in SCRAPED_FIELDS:
            value = item.get(field)
            if value not in (None, "") and target.get(field) != value:
                target[field] = value
                changed = True
        # Keep user-curated fields, but ensure legacy entries gain the schema.
        for field in ("abilities", "min_mc_version", "max_mc_version", "min_pk_version", "max_pk_version"):
            if field not in target:
                target[field] = [] if field == "abilities" else ""
                changed = True
        (updated if changed else unchanged).append(item["name"])

    missing = [
        {"name": entry.get("name", "(unnamed)"), "source_url": entry.get("source_url", ""),
         "resource_id": entry_resource_id(entry)}
        for index, entry in enumerate(existing)
        if index not in matched_existing
    ]

    report = {
        "generated_at_utc": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "existing_count": len(existing),
        "scraped_count": len(scraped),
        "result_count": len(merged),
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "not_seen_on_forum": missing,
        "ambiguous_matches": ambiguous,
        "note": "Not-seen entries are retained. They may be deleted, hidden, or temporarily unavailable; review before taking action.",
    }
    return merged, report


def load_json(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError(f"Expected a JSON array of objects in {path}")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("forum.json"),
                        help="Existing curated forum catalog (default: forum.json).")
    parser.add_argument("--output", type=Path, default=Path("forum.reconciled.json"),
                        help="Reconciled output; never overwrites the input by default.")
    parser.add_argument("--report", type=Path, default=Path("forum.reconciliation-report.json"),
                        help="Path for the reconciliation report.")
    parser.add_argument("--snapshot", action="store_true",
                        help="Write a raw scrape instead of reconciling with --input.")
    parser.add_argument("--year", type=int,
                        help="In --snapshot mode only, keep resources last updated in this year.")
    parser.add_argument("--pages", type=int,
                        help="Limit pages for testing/debugging; omit to crawl all pages.")
    parser.add_argument("--delay", type=float, default=0.5,
                        help="Seconds between listing-page requests (default: 0.5).")
    args = parser.parse_args()

    session = requests.Session()
    session.headers.update({
        "User-Agent": "PK-Addons resource forum scraper (https://github.com/CozmycDev/PK-Addons)"
    })
    try:
        scraped = fetch_listing_pages(session, args.delay, args.pages)
        if args.snapshot:
            if args.year is not None:
                scraped = [item for item in scraped if item["last_update"].endswith(str(args.year))]
            args.output.write_text(json.dumps(scraped, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Wrote {len(scraped)} resources to {args.output}")
            return 0

        if args.year is not None:
            parser.error("--year is snapshot-only. Reconciliation always crawls all years.")
        existing = load_json(args.input)
        merged, report = reconcile(existing, scraped)
        args.output.write_text(json.dumps(merged, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
        args.report.write_text(json.dumps(report, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    except (requests.RequestException, OSError, ValueError) as exc:
        print(f"Scrape/reconciliation failed: {exc}", file=sys.stderr)
        return 1

    print(f"Reconciled {len(scraped)} forum resources against {len(existing)} catalog entries.")
    print(f"Added: {len(report['added'])}; updated: {len(report['updated'])}; "
          f"unchanged: {len(report['unchanged'])}; not seen: {len(report['not_seen_on_forum'])}; "
          f"ambiguous: {len(report['ambiguous_matches'])}")
    print(f"Catalog: {args.output}\nReport: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
