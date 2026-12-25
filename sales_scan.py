"""Sales (compravendita) in the focus areas.

Both scanner daemons run run_sales(<their site>) between slots every
SALES_EVERY_SEC: one browser session sweeps the site's sale areas from
focus_areas.json ("sales": Immobiliare macro-areas, Idealista (sub)zones,
max price, min rooms) — ~580 listings / 24 pages on Immobiliare on
2026-10-18 — and the result is merged into data.noindex/milano_sales_latest.json:

- first / last seen (seen_ids_sales_milano.json), price drops;
- de-listing like the rentals: a listing missing from DELIST_AFTER_MISSES
  complete sweeps of its area in a row is hidden; unseen for STALE_DAYS →
  hidden, for REMOVE_AFTER_DAYS → dropped (the May 2026 rows go this way);
- location and OMI zone for listings without them (enrich_geo, omi_lookup);
- scoring.score_all_sales, then what renting a flat like it costs, from the
  rentals we hold: median €/m² of rentals within RENT_RADIUS_M of similar
  size and rooms → estimated_rent_mo (condo fees included) and gross
  estimated_yield_pct (rent alone).
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import math
import random
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import data_dir

BASE_DIR        = Path(__file__).resolve().parent
SALES_PATH      = data_dir.listings_path("milano", "sale")     # data.noindex/: no Spotlight
RENTALS_PATH    = data_dir.listings_path("milano", "rental")
SEEN_PATH       = BASE_DIR / "seen_ids_sales_milano.json"
LOG_PATH        = BASE_DIR / "sales_scans_milano.jsonl"
CONFIG_PATH     = BASE_DIR / "dashboard" / "focus_areas.json"

SALES_EVERY_SEC     = 12 * 3600       # once a night per site (scan_window; every 4 h until 2026-10-24)
DELIST_AFTER_MISSES = 2
STALE_DAYS          = 7
REMOVE_AFTER_DAYS   = 30
ROW_SOURCE          = {"immobiliare": "sale", "idealista": "idealista_sale"}
RENT_RADIUS_M       = (700, 1200)     # second radius when the first has too few
RENT_MIN_COMPS      = 5
RENT_FEES_PSQM      = 2.8           # condo fees €/m² a month, where too few rentals nearby state them (city median, 2026-12-24)


# The 17 Immobiliare macro-areas of Milan, readable — the areas the user can
# pick for sales (Tools-free: the "For sale" tab, api.py /api/sale-areas).
MACRO_NAMES = {
    "affori-bovisa": "Affori, Bovisa", "arco-della-pace-arena-pagano": "Arco della Pace, Arena, Pagano",
    "cenisio-sarpi-isola": "Cenisio, Sarpi, Isola", "centrale-repubblica": "Centrale, Repubblica",
    "centro": "Centro", "citta-studi-susa": "Città Studi, Susa",
    "fiera-sempione-city-life-portello": "Fiera, Sempione, City Life, Portello",
    "garibaldi-moscova-porta-nuova": "Garibaldi, Moscova, Porta Nuova", "genova-ticinese": "Genova, Ticinese",
    "navigli": "Navigli", "ponte-lambro-santa-giulia": "Ponte Lambro, Santa Giulia",
    "porta-romana-cadore-montenero": "Porta Romana, Cadore, Montenero",
    "porta-venezia-indipendenza": "Porta Venezia, Indipendenza", "porta-vittoria-lodi": "Porta Vittoria, Lodi",
    "quadronno-palestro-guastalla": "Quadronno, Palestro, Guastalla", "ripamonti-vigentino": "Ripamonti, Vigentino",
    "solari-washington": "Solari, Washington",
}
# Idealista's zones are wider than Immobiliare's macro-areas; for the focus
# areas a subzone fits better than the whole zone.
IDEALISTA_SUBZONES = {
    "porta-romana-cadore-montenero": ["porta-vittoria/porta-romana"],
    "genova-ticinese": ["navigli-bocconi/corso-genova"],
    "quadronno-palestro-guastalla": ["navigli-bocconi/mercalli-quadronno"],
}


def available_areas() -> list:
    return [{"slug": s, "name": n} for s, n in MACRO_NAMES.items()]


def idealista_zones_for(macros: list) -> list:
    """Idealista zones covering these macro-areas (fetch_idealista's own
    matching); a subzone is dropped when its whole zone is listed anyway."""
    from fetch_idealista import _match_zones_for_immo_areas, to_url_slug
    out: list = []
    for m in macros:
        for z in IDEALISTA_SUBZONES.get(m) or [to_url_slug(n) for n in _match_zones_for_immo_areas([m])]:
            if z not in out:
                out.append(z)
    return [z for z in out if "/" not in z or z.split("/")[0] not in out]


def set_sale_areas(macros: list, max_price=None, min_rooms=None) -> dict:
    """Save the chosen sale areas (and filters) to focus_areas.json and make
    both daemons sweep at their next pause (≤ ~20 min)."""
    d = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    s = d.setdefault("sales", {})
    s["immobiliare"] = [m for m in macros if m in MACRO_NAMES]
    s["idealista"] = idealista_zones_for(s["immobiliare"])
    if max_price is not None:
        s["max_price"] = int(max_price)
    if min_rooms is not None:
        s["min_rooms"] = int(min_rooms)
    CONFIG_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False))
    for source in ROW_SOURCE:
        _state_path(source).unlink(missing_ok=True)
    return s


def config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text()).get("sales") or {}
    except (OSError, ValueError):
        return {}


def _state_path(source: str) -> Path:
    return BASE_DIR / f".sales_last_{source}"


def sales_due(source: str) -> bool:
    if not config().get(source):
        return False
    try:
        last = float(_state_path(source).read_text().strip())
    except (OSError, ValueError):
        last = 0.0
    return time.time() - last >= SALES_EVERY_SEC


# ── Sweeps ───────────────────────────────────────────────────────────────────

async def _sweep_immobiliare(browser, areas: list, max_price: int, min_rooms: int,
                             delay: float = 2.5, city: str = "milano", label: str = "Milano",
                             base: str = "https://www.immobiliare.it/vendita-case/milano/") -> tuple:
    """Every page of each sale macro-area (base + area; sea_sales.py passes
    another town). → (rows, {area: area} read to the last page, page loads)."""
    from browser_session import PageTimeout, timed
    from fetch_listings import parse_listing
    rows, complete, loads = [], {}, 0
    for i, area in enumerate(areas):
        seen_here: set = set()
        finished = False
        print(f"\n    sale area: {area}", end="", flush=True)
        for page in range(1, 61):
            params = {"prezzoMassimo": max_price}
            if min_rooms:
                params["localiMinimo"] = min_rooms
            if page > 1:
                params["pag"] = page
            url = f"{base}{area}/?{urlencode(params)}"
            data = None
            for attempt in (1, 2):
                try:
                    tab = await browser.get(url)
                    loads += 1
                    await asyncio.sleep(delay if attempt == 1 else delay + 4)
                    raw = await timed(tab.evaluate("JSON.stringify(window.__NEXT_DATA__)"),
                                      what="read __NEXT_DATA__")
                    data = json.loads(raw)["props"]["pageProps"]["dehydratedState"]["queries"][0]["state"]["data"]
                    break
                except PageTimeout:
                    await browser.restart()
                    break
                except Exception:
                    continue
            if data is None:
                print(f" p{page}: unreadable — area not read in full", end="", flush=True)
                break
            results = data.get("results") or []
            if not results:
                finished = True
                break
            ids = {str((r.get("realEstate") or {}).get("id")) for r in results}
            if page > 1 and ids <= seen_here:
                finished = True
                break
            seen_here |= ids
            for item in results:
                l = parse_listing(item, city, label)
                if l:
                    l["source"], l["scan_area"] = "sale", area
                    rows.append(l)
            print(f" p{page}", end="", flush=True)
            if page >= (data.get("maxPages") or page):
                finished = True
                break
        if finished:
            complete[area] = area
        if i < len(areas) - 1:
            await asyncio.sleep(random.uniform(4, 8))
    return rows, complete, loads


async def _sweep_idealista(browser, zones: list, max_price: int, min_rooms: int) -> tuple:
    from fetch_idealista import _fetch_sale_async
    complete: dict = {}
    rows, _skipped = await _fetch_sale_async(60, zones, max_price, 0, min_rooms, 3.0, browser,
                                             complete=complete)
    for l in rows:
        l["source"] = "idealista_sale"
    return rows, complete, None


# ── Merge ────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _locked(path: Path = SALES_PATH):
    with open(path.with_suffix(path.suffix + ".lock"), "w") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _merge(existing: list, fresh: list, row_source: str, swept: set, seen: dict) -> tuple:
    """→ (rows, counts, new ids). Only rows of `row_source` are touched."""
    today = date.today().isoformat()
    by_id = {str(l.get("id")): l for l in existing}
    fresh_ids = {str(l["id"]) for l in fresh}
    out, counts = [], {"new": 0, "missed": 0, "hidden": 0, "dropped": 0, "price_drops": 0}
    new_ids = []
    for f in fresh:
        lid = str(f["id"])
        old = by_id.get(lid) or {}
        row = {**old, **{k: v for k, v in f.items() if v is not None}}
        for k in ("missed_sweeps", "delisted_date"):
            row.pop(k, None)
        row["is_stale"] = False
        if lid not in seen:
            counts["new"] += 1
            new_ids.append(f["id"])
        row["first_seen_date"] = (seen.get(lid) or {}).get("first_seen_date") or old.get("first_seen_date") or today
        row["last_seen_date"] = today
        was, now = old.get("price"), f.get("price")
        if was and now and now < was:
            row["previous_price"], row["price_changed_date"] = was, today
            counts["price_drops"] += 1
        seen[lid] = {"first_seen_date": row["first_seen_date"], "last_seen_date": today}
        out.append(row)
    cut_stale = (date.today() - timedelta(days=STALE_DAYS)).isoformat()
    cut_drop = (date.today() - timedelta(days=REMOVE_AFTER_DAYS)).isoformat()
    for l in existing:
        lid = str(l.get("id"))
        if lid in fresh_ids:
            continue
        if (l.get("source") or "sale") != row_source:
            out.append(l)
            continue
        last = str(l.get("last_seen_date") or l.get("first_seen_date") or "")[:10]
        if last and last < cut_drop:
            counts["dropped"] += 1
            seen.pop(lid, None)
            continue
        if l.get("scan_area") in swept and not l.get("is_stale"):
            l["missed_sweeps"] = (l.get("missed_sweeps") or 0) + 1
            if l["missed_sweeps"] >= DELIST_AFTER_MISSES:
                l["is_stale"], l["delisted_date"] = True, today
                counts["hidden"] += 1
            else:
                counts["missed"] += 1
        if last and last < cut_stale:
            l["is_stale"] = True
        out.append(l)
    return list({str(l.get("id")): l for l in out}.values()), counts, new_ids


# ── Enrichment and estimates ─────────────────────────────────────────────────

def enrich_rows(rows: list) -> int:
    """Location + POIs for rows without coordinates or metro data (cached by
    source:id like the rentals), then OMI polygon fields where missing."""
    import enrichment_cache as ec
    from enrich_geo import enrich_batch
    ec.load()
    def _due(l):
        cached = ec.get(l["source"], l["id"])
        # Never enriched, or enriched while it had no place and has one now
        # (fetch_subito places some rows later, by the zone their text names).
        return cached is None or (cached.get("geo_score") is None and l.get("latitude") is not None)
    todo = [l for l in rows if not l.get("is_stale") and (l.get("metro_nearest_dist_m") is None) and _due(l)]
    if todo:
        results = enrich_batch(todo)
        ec.bulk_save([(l["source"], l["id"], g) for l, g in zip(todo, results)])
    for l in rows:
        cached = ec.get(l.get("source") or "sale", l["id"])
        if cached:
            l.update({k: v for k, v in cached.items() if k not in ec.META_KEYS and v is not None})
    import omi_lookup
    for l in rows:
        if l.get("omi_compr_mid") is None and l.get("latitude") and l.get("longitude"):
            zone, src = omi_lookup.lookup_for_city(float(l["latitude"]), float(l["longitude"]), city="milano")
            if zone:
                l.update({"omi_zona": zone["zona"], "omi_fascia": zone["fascia"], "omi_descr": zone["descr"],
                          "omi_loc_min": zone["loc_min"], "omi_loc_max": zone["loc_max"], "omi_loc_mid": zone["loc_mid"],
                          "omi_compr_min": zone["compr_min"], "omi_compr_max": zone["compr_max"],
                          "omi_compr_mid": zone["compr_mid"], "omi_source": src})
    return len(todo)


def _relocate(rows: list) -> int:
    """Sales to the house number their text gives (stated_address), else
    zone-only ones to the street it names (fetch_subito relocate_zone_only);
    neighbourhood names from sales and rentals, as the rentals cover the
    whole city."""
    try:
        from fetch_subito import relocate_zone_only
        from stated_address import place_stated
        try:
            rentals = json.loads(RENTALS_PATH.read_text())
        except (OSError, ValueError):
            rentals = []
        return place_stated(rows, rows + rentals) + relocate_zone_only(rows, rows + rentals)
    except Exception as exc:
        print(f"  [place] skipped ({type(exc).__name__}: {exc})")
        return 0


def _dist_m(a: tuple, b: tuple) -> float:
    r = math.pi / 180
    x = (b[1] - a[1]) * r * math.cos((a[0] + b[0]) / 2 * r)
    return 6371000 * math.hypot(x, (b[0] - a[0]) * r)


# What a flat of this quality asks against the median of the similar rentals
# near it (2026-12-24, the user: "dovremmo confrontare le case con la stessa
# qualità"). Measured on the 1,594 rentals of 50–120 m² in the user's zones
# after their photos were all read — no longer mostly the cheap ones. 90 %
# intervals: grade 8+ +3…+9 % over a 7, under 7 −7…−3 %, a condition below
# "renovated" −10…−6 %. "Casa vera" adds nothing once the grade is known.
# With them the estimate for a flat graded 8+ goes from 8 % short to 1 %.
# A flat that needs work counts as "good condition": too few such rentals (5).
RENT_BY_GRADE = ((8, 1.09), (7, 1.03), (0, 0.98))
RENT_NO_GRADE = 1.01
RENT_PLAIN = 0.92


def rent_quality(l: dict) -> tuple[float, bool]:
    """(factor on the median rent nearby for a flat of this one's quality,
    whether its photos were read — else its stated condition alone)."""
    from comps_engine import _stated_condition_group
    grade = l.get("photo_grade")
    f = RENT_NO_GRADE if grade is None else next(v for g, v in RENT_BY_GRADE if grade >= g)
    if _stated_condition_group(l) in ("standard", "needs_work"):
        f *= RENT_PLAIN
    return round(f, 2), grade is not None


def estimate_rents(sales: list) -> int:
    """What renting a flat like each sale costs a month, condo fees included
    (estimated_rent_mo / _psqm / _n_comps / _method), and the gross
    estimated_yield_pct — from the visible rentals near it: within
    RENT_RADIUS_M, size within ±30 %, rooms within ±1; median €/m² × m² ×
    rent_quality(), so buying is set against renting a flat of the same
    quality. The factor and its basis go in estimated_rent_method
    ("rentals_700m;q=+9;photos"), a text column online already.

    With the fees since 2026-12-24: the card sets it against the mortgage
    payment plus the condo fees, and a tenant pays those too — without them
    buying looked ~€150 a month dearer than it is (median, 883 sales). They
    come from the rentals that state them (4 in 5); the yield stays on the
    rent alone."""
    try:
        rentals = json.loads(RENTALS_PATH.read_text())
    except (OSError, ValueError):
        return 0
    pool = []
    for r in rentals:
        if (r.get("is_stale") or r.get("excluded") or not (r.get("latitude") and r.get("longitude"))
                or not (r.get("sqm") and r.get("rent_mo")) or not 15 <= float(r["sqm"]) <= 400):
            continue
        sqm, rent = float(r["sqm"]), float(r["rent_mo"])
        fees_known = bool(r.get("spese_condominiali") or r.get("condo_included"))
        pool.append((float(r["latitude"]), float(r["longitude"]), sqm, r.get("rooms") or 0, rent / sqm,
                     max(rent, float(r.get("effective_rent_mo") or 0)) / sqm if fees_known else None))
    n_done = 0
    for s in sales:
        if s.get("is_stale") or not (s.get("latitude") and s.get("longitude") and s.get("sqm") and s.get("price")):
            continue
        here, sqm, rooms = (float(s["latitude"]), float(s["longitude"])), float(s["sqm"]), s.get("rooms") or 0
        for radius in RENT_RADIUS_M:
            dlat = radius / 111_000
            near = [p for p in pool
                    if abs(p[0] - here[0]) <= dlat and abs(p[1] - here[1]) <= dlat * 1.5
                    and 0.7 * sqm <= p[2] <= 1.3 * sqm and (not rooms or not p[3] or abs(p[3] - rooms) <= 1)
                    and _dist_m(here, (p[0], p[1])) <= radius]
            if len(near) >= RENT_MIN_COMPS:
                base = statistics.median(p[4] for p in near)
                stated = [p[5] for p in near if p[5] is not None]
                fees = max(0, statistics.median(stated) - base) if len(stated) >= RENT_MIN_COMPS else RENT_FEES_PSQM
                quality, seen = rent_quality(s)          # on the rent: the fees don't follow the finishes
                base *= quality
                psqm = base + fees
                s.update({"estimated_rent_mo": round(psqm * sqm / 10) * 10, "estimated_rent_psqm": round(psqm, 2),
                          "estimated_rent_n_comps": len(near),
                          "estimated_rent_method": f"rentals_{radius}m;q={round((quality - 1) * 100):+d};{'photos' if seen else 'stated'}",
                          # 0–100 (an INTEGER column online): 15+ comparable rentals → 80, 5–14 → 50
                          "estimated_rent_confidence": 80 if len(near) >= 15 else 50,
                          "estimated_yield_pct": round(base * sqm * 12 / float(s["price"]) * 100, 2)})
                n_done += 1
                break
    return n_done


# ── Run ──────────────────────────────────────────────────────────────────────

def rescore_sales(log=print) -> dict:
    """The steps after a sweep, on the sales file as it is: listing pages,
    scoring, photo verdicts, rent estimates — no sweep (a page read since,
    e.g. a nuda proprietà found on it)."""
    import scoring
    from listing_details import apply_details
    from dashboard_io import write_snapshot
    with _locked():
        rows = json.loads(SALES_PATH.read_text())
        _relocate(rows)
        applied = apply_details(rows)
        with contextlib.redirect_stderr(open("/dev/null", "w")):
            scored = scoring.score_all_sales(rows)
        evals = scoring.twin_photo_evals(scored, scoring.load_photo_evals())   # one verdict per flat
        cap = scoring._load_settings().get("photo_contradicts_cap", 69)
        for l in scored:
            scoring.apply_photo_verdict(l, evals, cap)
            scoring.apply_gem_rule(l)
        estimate_rents(scored)
        write_snapshot(SALES_PATH, [{k: v for k, v in l.items() if k != "omi"} for l in scored])
    def hidden(l):        # "_excluded" until the file is written
        return l.get("excluded") or l.get("_excluded")

    rec = {"pages_applied": applied, "excluded": sum(1 for l in scored if hidden(l)),
           "nuda": sum(1 for l in scored if l.get("is_nuda_proprieta")),
           "visible": sum(1 for l in scored if not l.get("is_stale") and not hidden(l))}
    log(f"Sales rescored — {rec}")
    return rec


def run_sales(source: str, log=print) -> dict:
    """Sweep `source`'s sale areas, merge, enrich, score, estimate rents,
    write. Returns the numbers (also appended to LOG_PATH)."""
    cfg = config()
    areas = cfg.get(source) or []
    max_price, min_rooms = int(cfg.get("max_price") or 0), int(cfg.get("min_rooms") or 0)
    rec = {"at": datetime.now().isoformat(timespec="seconds"), "source": source, "areas": areas}
    _state_path(source).write_text(str(time.time()))
    if not areas:
        return rec
    t0 = time.time()
    from browser_session import BrowserSession

    async def _run():
        browser = BrowserSession(source, background=True)
        await browser.start()
        try:
            if source == "immobiliare":
                return await _sweep_immobiliare(browser, areas, max_price, min_rooms)
            return await _sweep_idealista(browser, areas, max_price, min_rooms)
        finally:
            browser.stop()

    fresh, complete, loads = asyncio.run(_run())
    # The sites' own filters, again: a redirected page can drop them. One row
    # per id: a listing can slide onto the next page mid-sweep and come back
    # twice (Supabase rejects a batch holding the same id twice).
    fresh = list({str(l["id"]): l for l in fresh
                  if (not max_price or (l.get("price") or 0) <= max_price)
                  and (not min_rooms or not l.get("rooms") or l["rooms"] >= min_rooms)}.values())
    rec.update(found=len(fresh), complete=sorted(complete), pages=loads)

    import scoring
    from dashboard_io import write_snapshot
    with _locked():
        try:
            existing = json.loads(SALES_PATH.read_text()) if SALES_PATH.exists() else []
        except ValueError:
            existing = []
        try:
            seen = json.loads(SEEN_PATH.read_text())
        except (OSError, ValueError):
            seen = {str(l["id"]): {"first_seen_date": l.get("first_seen_date"),
                                   "last_seen_date": l.get("last_seen_date")} for l in existing if l.get("id")}
        rows, counts, new_ids = _merge(existing, fresh, ROW_SOURCE[source], set(complete.values()), seen)
        rec.update(counts)
        rec["geocoded"] = enrich_rows(rows)
        rec["moved"] = _relocate(rows)
        # Listing pages read by the drip (condo fees, heating, gallery…).
        from listing_details import apply_details
        rec["pages_applied"] = apply_details(rows)
        with contextlib.redirect_stderr(open("/dev/null", "w")):
            scored = scoring.score_all_sales(rows)
        # What the photos showed (photo_eval): same stamp and cap as rentals.
        evals = scoring.twin_photo_evals(scored, scoring.load_photo_evals())   # one verdict per flat
        cap = scoring._load_settings().get("photo_contradicts_cap", 69)
        for l in scored:
            scoring.apply_photo_verdict(l, evals, cap)
            scoring.apply_gem_rule(l)
        rec["photo_verdicts"] = sum(1 for l in scored if l.get("photo_deal"))
        rec["rent_estimates"] = estimate_rents(scored)
        clean = [{k: v for k, v in l.items() if k != "omi"} for l in scored]
        write_snapshot(SALES_PATH, clean)
        SEEN_PATH.write_text(json.dumps(seen))
    # The morning email picks the ones that fit the user (email_digest.sales_for_you).
    from fetch_rentals import _queue_digest
    _queue_digest(new_ids)
    rec["visible"] = sum(1 for l in clean if not l.get("is_stale"))
    rec["seconds"] = round(time.time() - t0)
    with open(LOG_PATH, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    log(f"Sales — {source}: {rec['found']} found ({len(complete)}/{len(areas)} areas in full), "
        f"{counts['new']} new, {counts['hidden']} hidden, {counts['dropped']} dropped, "
        f"{rec['rent_estimates']} rent estimates · {rec['visible']} visible")
    return rec
