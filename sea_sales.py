"""La Maddalena (Sardinia): flats for sale by the sea, next to Milan's.

2026-12-24, the user: the sales part only — a summer place, so no rentals,
no rent comparison, no metro, no zones A and B. Kept from Milan: the sweep,
price against similar homes, price drops, photo grade, how long an ad has
been online. In the dashboard: For sale → La Maddalena.

Both scanner daemons run due() / run() between slots, once a day per site.
The sweep runs in a process of its own ("python3 sea_sales.py sweep
idealista"): fetch_idealista keeps the city in module globals, and switching
them inside the daemon would send its next Milan slot to Sardinia.

Its own files: data.noindex/la_maddalena_sales_latest.json, the seen ids,
the log and the last-run marks. Nothing goes in the morning email.
Limits (max price, min m²): dashboard/focus_areas.json "sea".
Beaches and the ferry landing: dashboard/la_maddalena_sea.json, which the
dashboard reads too.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import data_dir
import sales_scan
from sales_scan import BASE_DIR, CONFIG_PATH, ROW_SOURCE

CITY, LABEL, SLUG = "la_maddalena", "La Maddalena", "la-maddalena"
PATH        = data_dir.listings_path(CITY, "sale")
PLACES_PATH = data_dir.path("la_maddalena_places.json")      # street → [lat, lng], or null when not found
SEEN_PATH   = data_dir.path("seen_ids_sales_la_maddalena.json")
LOG_PATH    = BASE_DIR / "sales_scans_la_maddalena.jsonl"
SEA_PATH    = BASE_DIR / "dashboard" / "la_maddalena_sea.json"
SHOPS_PATH  = BASE_DIR / "la_maddalena_pois.json"

EVERY_SEC   = 24 * 3600
SWEEP_MAX_SEC = 20 * 60        # a dozen pages per site: well under this
MAX_PAGES   = 20
DEFAULTS    = {"max_price": 300_000, "min_sqm": 45}
VIEWBOX     = "9.36,41.265,9.49,41.20"      # La Maddalena and Caprera, for the geocoder

# A week or two a year, not a flat: common ads on this coast.
TIMESHARE_RX = re.compile(r"multi\s?-?propriet|proprietà turnaria|quota settimanale", re.I)


def config() -> dict:
    try:
        return {**DEFAULTS, **(json.loads(CONFIG_PATH.read_text()).get("sea") or {})}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def _state_path(source: str) -> Path:
    return BASE_DIR / f".sales_last_{CITY}_{source}"


def due(source: str) -> bool:
    if source not in ROW_SOURCE or config().get("off"):
        return False
    try:
        last = float(_state_path(source).read_text().strip())
    except (OSError, ValueError):
        last = 0.0
    return time.time() - last >= EVERY_SEC


def run(source: str, log=print) -> None:
    """The day's sweep of one site, in its own process (see the top)."""
    _state_path(source).write_text(str(time.time()))      # a failure waits for tomorrow, not a loop
    p = subprocess.run([sys.executable, "-u", str(Path(__file__).resolve()), "sweep", source],
                       cwd=BASE_DIR, timeout=SWEEP_MAX_SEC, stderr=subprocess.STDOUT,
                       stdout=subprocess.PIPE, text=True)
    lines = [x for x in (p.stdout or "").splitlines() if x.strip()]
    log(next((x for x in reversed(lines) if x.startswith(LABEL)), None)
        or f"✗ {LABEL} — {source}: exit {p.returncode}: {' / '.join(lines[-3:])[:300]}")


# ── Place ────────────────────────────────────────────────────────────────────

def _dist_m(a: tuple, b: tuple) -> float:
    return sales_scan._dist_m(a, b)


def street_of(l: dict) -> str | None:
    """"via giuseppe garibaldi" from an address that names a street."""
    from geo_index import split_address
    # "Via Cairoli s.n.c" (no house number) and "Traversa di Via Padule" are
    # still that street: 40 of the first sweep's flats had no place for it.
    at = re.sub(r"\bs\.?\s?n\.?\s?c\b\.?|^\s*traversa\s+(?:di\s+)?(?=via\b)", "", str(l.get("address") or ""), flags=re.I)
    street, _ = split_address(re.sub(r",?\s*La Maddalena.*$", "", at, flags=re.I))
    return street or None


def _geocode(street: str) -> list | None:
    q = urllib.parse.urlencode({"format": "json", "limit": "3", "countrycodes": "it", "viewbox": VIEWBOX,
                                "bounded": "1", "street": street, "city": LABEL})
    req = urllib.request.Request(f"https://nominatim.openstreetmap.org/search?{q}",
                                 headers={"User-Agent": "python-street-lookup/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        hits = json.loads(r.read())
    from fetch_listings import is_outside_city_bbox
    for h in hits:
        lat, lng = float(h["lat"]), float(h["lon"])
        # "La Maddalena" itself is an answer to a street it doesn't know.
        if h.get("class") == "highway" and not is_outside_city_bbox(lat, lng, CITY):
            return [round(lat, 5), round(lng, 5)]
    return None


def place(rows: list) -> int:
    """Coordinates for rows without them: the street's middle, from the other
    listings on it, else OpenStreetMap (cached). → rows placed."""
    try:
        known = json.loads(PLACES_PATH.read_text())
    except (OSError, ValueError):
        known = {}
    on_street: dict = {}
    for l in rows:
        if l.get("latitude") and l.get("longitude") and l.get("geo_precision") != "street" and street_of(l):
            on_street.setdefault(street_of(l), []).append((float(l["latitude"]), float(l["longitude"])))
    n = asked = 0
    for l in rows:
        if l.get("is_stale") or l.get("latitude"):
            continue
        s = street_of(l)
        if not s:
            continue
        if s in on_street:
            at = [statistics.median(p[i] for p in on_street[s]) for i in (0, 1)]
        else:
            if s not in known:
                try:
                    time.sleep(1.1 if asked else 0)      # the service's limit: one a second
                    asked += 1
                    known[s] = _geocode(s)
                except Exception as exc:
                    print(f"  [place] {type(exc).__name__}: {exc}")
                    continue
            at = known[s]
        if at:
            l.update(latitude=round(at[0], 5), longitude=round(at[1], 5), geo_precision="street")
            n += 1
    if asked:
        PLACES_PATH.write_text(json.dumps(known, ensure_ascii=False, indent=0))
    return n


def sea() -> dict:
    return json.loads(SEA_PATH.read_text())


def location_score(port_m: float, beach_m: float) -> int:
    """0–100, half the town and the ferry, half the beach: full marks within
    300 m, none past 2.5 km. A first yardstick — the user's own rules for a
    place by the sea come after they have looked at some flats."""
    part = lambda m: max(0.0, min(1.0, (2500 - m) / 2200)) * 50
    return round(part(port_m) + part(beach_m))


def locate(rows: list) -> None:
    """Location score, nearest supermarket, OMI price zone."""
    import omi_lookup
    s = sea()
    port = (s["port"]["lat"], s["port"]["lng"])
    beaches = [(b["lat"], b["lng"]) for b in s["beaches"]]
    try:
        shops = [(p["lat"], p["lon"]) for p in json.loads(SHOPS_PATH.read_text())["supermarket"]]
    except (OSError, ValueError, KeyError):
        shops = []
    for l in rows:
        if not (l.get("latitude") and l.get("longitude")):
            l["geo_score"] = None
            continue
        here = (float(l["latitude"]), float(l["longitude"]))
        l["geo_score"] = location_score(_dist_m(here, port), min(_dist_m(here, b) for b in beaches))
        if shops:
            l["supermarket_nearest_dist_m"] = round(min(_dist_m(here, p) for p in shops))
        zone, src = omi_lookup.lookup_for_city(*here, city=CITY)
        if zone:
            l.update({"omi_zona": zone["zona"], "omi_fascia": zone["fascia"], "omi_descr": zone["descr"],
                      "omi_compr_min": zone["compr_min"], "omi_compr_max": zone["compr_max"],
                      "omi_compr_mid": zone["compr_mid"], "omi_source": src})


# ── Scoring ──────────────────────────────────────────────────────────────────

def _is_timeshare(l: dict) -> bool:
    return bool(TIMESHARE_RX.search(f"{l.get('title') or ''} {l.get('description') or ''}"))


def recheck_fakes(rows: list) -> None:
    """The bait check again on the rows as they are: a flag set by an older
    rule ("porto turistico" read as Porto) goes at the next rescore."""
    from fetch_listings import detect_fake_listing
    for l in rows:
        if l.get("is_fake") and not (l.get("is_misrepresented_address") or l.get("is_outside_city")):
            l["is_fake"] = detect_fake_listing(l.get("title"), l.get("description"), CITY)


def undeclared_auctions(rows: list) -> int:
    """An auctioned flat is posted by every agency that assists bidders (one
    on Via Don Vico: 25 ads, 2026-12-24), and some leave the auction out. The
    same street, exact price and size as one that says so → an auction."""
    sold = {}
    for l in rows:
        if l.get("is_auction") and not l.get("is_auction_twin") and l.get("sqm") and street_of(l):
            sold.setdefault((street_of(l), l.get("price")), []).append(l["sqm"])
    n = 0
    for l in rows:
        if l.pop("is_auction_twin", None):
            l["is_auction"] = False              # judged again: its twins may be gone
        if not l.get("is_auction") and l.get("sqm") and any(
                abs(m - l["sqm"]) <= 0.05 * l["sqm"] for m in sold.get((street_of(l), l.get("price")), [])):
            l["is_auction"] = l["is_auction_twin"] = True
            n += 1
    return n


def sea_reading(r: dict) -> dict:
    """A photo reading without what only makes sense in Milan: the sea in the
    photos hid a listing there ("not_in_city"), and "casa vera" is a home to
    live in all year. The user's own verdict stays."""
    return {**r, "living": None, "red_flags": [f for f in r.get("red_flags") or [] if f != "not_in_city"]}


def _finish(rows: list) -> tuple[list, dict]:
    """Listing pages, place, score and photo verdicts. → (rows, numbers)."""
    import scoring
    from listing_details import apply_details
    rec = {"pages_applied": apply_details(rows)}
    rec["placed"] = place(rows)
    locate(rows)
    recheck_fakes(rows)
    rec["auction_twins"] = undeclared_auctions(rows)
    for l in rows:
        if _is_timeshare(l):
            l["is_nuda_proprieta"] = True        # not the whole ownership: hidden with those
    with contextlib.redirect_stderr(open("/dev/null", "w")):
        scored = scoring.score_all_sales(rows)
    evals = scoring.twin_photo_evals(scored, scoring.load_photo_evals())
    evals = {k: sea_reading(r) for k, r in evals.items()}
    cap = scoring._load_settings().get("photo_contradicts_cap", 69)
    for l in scored:
        scoring.apply_photo_verdict(l, evals, cap)
        scoring.apply_gem_rule(l)
        for k in [k for k in l if k.startswith("estimated_rent") or k in ("estimated_yield_pct", "est_yield_pct",
                                                                          "est_rent_mo", "omi_rent_raw")]:
            l[k] = None                          # no rents here: nothing to set buying against
    rec["photo_verdicts"] = sum(1 for l in scored if l.get("photo_deal"))
    rec["visible"] = sum(1 for l in scored if not l.get("is_stale") and not (l.get("excluded") or l.get("_excluded")))
    return [{k: v for k, v in l.items() if k != "omi"} for l in scored], rec


def rescore(log=print) -> dict:
    """The steps after a sweep on the file as it is (a page or photos read
    since)."""
    from dashboard_io import write_snapshot
    with sales_scan._locked(PATH):
        rows, rec = _finish(json.loads(PATH.read_text()))
        write_snapshot(PATH, rows)
    log(f"{LABEL} rescored — {rec}")
    return rec


def apply_readings(log=print) -> None:
    """After a photo reading: rescore when it covered one of these flats."""
    try:
        rows = json.loads(PATH.read_text())
        from photo_eval import load_results
        read = load_results()
    except (OSError, ValueError):
        return
    if any((read.get(str(l["id"])) or {}).get("read_at", "") > (l.get("photo_read_at") or "")
           for l in rows if not l.get("is_stale")):
        rescore(log)


# ── Sweep (in its own process) ───────────────────────────────────────────────

def keep(l: dict, cfg: dict) -> bool:
    """The limits again: a redirected page can drop the site's filters."""
    price, sqm = l.get("price") or 0, l.get("sqm")
    return (0 < price <= int(cfg["max_price"]) and (sqm is None or sqm >= int(cfg["min_sqm"]))
            and not _is_timeshare(l))


def merge(existing: list, fresh: list, row_source: str, complete: bool, seen: dict) -> tuple:
    """sales_scan._merge with the whole town as the one area swept."""
    for l in fresh:
        l.update(city=CITY, scan_area=SLUG)
    for l in existing:
        l["scan_area"] = SLUG                    # the May rows have none: they leave when missed
    return sales_scan._merge(existing, fresh, row_source, {SLUG} if complete else set(), seen)


def sweep(source: str) -> dict:
    cfg = config()
    max_price = int(cfg["max_price"])
    t0 = time.time()
    from browser_session import BrowserSession

    async def _go():
        browser = BrowserSession(source, background=True)
        await browser.start()
        try:
            if source == "immobiliare":
                rows, complete, _ = await sales_scan._sweep_immobiliare(
                    browser, [SLUG], max_price, 0, city=CITY, label=LABEL,
                    base="https://www.immobiliare.it/vendita-case/")
                return rows, complete
            import fetch_idealista
            fetch_idealista._apply_city(CITY)
            complete: dict = {}
            rows, skipped = await fetch_idealista._fetch_sale_async(MAX_PAGES, [], max_price, 0, 0, 3.0,
                                                                    browser, complete=complete)
            if skipped:
                print(f"  skipped: {skipped}")
            return rows, complete
        finally:
            browser.stop()

    found, complete = asyncio.run(_go())
    fresh = list({str(l["id"]): {**l, "source": ROW_SOURCE[source]} for l in found if keep(l, cfg)}.values())
    rec = {"at": datetime.now().isoformat(timespec="seconds"), "source": source,
           "read": len(found), "found": len(fresh), "complete": bool(complete)}

    from dashboard_io import write_snapshot
    with sales_scan._locked(PATH):
        try:
            existing = json.loads(PATH.read_text())
        except (OSError, ValueError):
            existing = []
        try:
            seen = json.loads(SEEN_PATH.read_text())
        except (OSError, ValueError):
            seen = {str(l["id"]): {"first_seen_date": l.get("first_seen_date"),
                                   "last_seen_date": l.get("last_seen_date")} for l in existing}
        rows, counts, _new = merge(existing, fresh, ROW_SOURCE[source], bool(complete), seen)
        rows, done = _finish(rows)
        write_snapshot(PATH, rows)
        SEEN_PATH.write_text(json.dumps(seen))
    rec.update(counts, **done, seconds=round(time.time() - t0))
    with open(LOG_PATH, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    print(f"\n{LABEL} — {source}: {rec['found']} found of {rec['read']} read"
          f"{'' if complete else ' (not to the last page)'}, {counts['new']} new, {counts['price_drops']} price drops, "
          f"{counts['hidden']} hidden · {rec['visible']} visible")
    return rec


if __name__ == "__main__":
    if sys.argv[1:2] == ["sweep"] and sys.argv[2:3] and sys.argv[2] in ROW_SOURCE:
        sweep(sys.argv[2])
    elif sys.argv[1:2] == ["rescore"]:
        rescore()
    else:
        raise SystemExit("usage: sea_sales.py sweep immobiliare|idealista · sea_sales.py rescore")
