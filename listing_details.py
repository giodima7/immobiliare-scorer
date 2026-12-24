"""Listing-page details — the fields search results don't carry.

Search pages give price, size, rooms and (Immobiliare) the feature list.
Condition, heating, energy class, year built, bathrooms and condo fees for
Idealista, and energy class / year / condo fees / contract type for
Immobiliare, only exist on each listing's own page. Fetching ~10k pages
at once would get the scanners blocked, so the scanner daemons drip them
in while they wait for the next daily scan: a few pages every ~20 min
during the day, the listings that could earn a label first.

Results live in their own store (DETAIL_DB_PATH, one row per listing id)
instead of being written into the shared listings file: three processes
already rewrite that file, and a re-scan replaces whole rows. score_all()
applies the cache on every scoring run (apply_details), so whichever path
rescored last, the details are there.

The store is SQLite since 2026-11-21. It was one JSON file (25k entries,
70 MB, 83 % photo lists and descriptions) rewritten whole after every batch
of pages — 27–124 times a day, 0.9–6.8 GB — and parsed whole by every
reader. Each full load or save left hundreds of MB in the process (macOS
keeps freed large blocks: +2.6 GB after 10 loads). Now a batch writes its
own rows (~14 ms, nothing kept) and a full load parses one small JSON per
row (+22 MB kept, peak +171 MB, 290 ms vs 360–460 ms); load_cache(slim=True)
leaves the photo lists and descriptions out (peak +63 MB).
"""
from __future__ import annotations

import data_dir
import asyncio
import fcntl
import json
import os
import random
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DETAIL_DB_PATH = data_dir.path("detail_cache_milano.sqlite")      # data.noindex/: no Spotlight
# The JSON store before 2026-11-21: imported into DETAIL_DB_PATH by the first
# process that opens it, then renamed *.json.imported (kept as a backup).
DETAIL_JSON_PATH = data_dir.path("detail_cache_milano.json")
RENTALS_PATH = data_dir.listings_path("milano", "rental")   # data.noindex/: no Spotlight
SALES_PATH = data_dir.listings_path("milano", "sale")       # sales_scan.py
SEA_SALES_PATH = data_dir.listings_path("la_maddalena", "sale")     # sea_sales.py
SALE_SOURCE = {"immobiliare": "sale", "idealista": "idealista_sale"}

# Fields a listing page can supply. apply_details() only fills gaps, with
# two exceptions below — fresh search data wins otherwise.
DETAIL_KEYS = ("condition", "heating_type", "energy_class", "year_built",
               "bathrooms", "has_balcony", "has_parking", "furnished",
               "is_external", "spese_condominiali", "photo_count",
               "contract_type", "availability", "published_date",
               "air_conditioning", "heating_mo", "condo_included",
               "deposit_months", "deposit_eur")

# Not a flat to buy: bare ownership / usufruct / a right of residence, or an
# auction. Search results rarely say so (Immobiliare 133654382, Via Maestri
# Campionesi: "Appartamento …" in the title, nuda proprietà only on its
# page). Applied to sale rows only (apply_details) — sales_scan / the
# dashboard leave them out.
_NUDA_RX = re.compile(r"nuda\s+propriet|nuda\s+prop\b|usufrutt|diritto\s+di\s+abitazione|"
                      r"diritto\s+d['’]?\s*uso", re.I)
_AUCTION_RX = re.compile(r"\b(?:all['’]\s*)?asta\b|vendita\s+giudiziari|procedura\s+esecutiva", re.I)
SALE_ONLY_FLAGS = ("is_nuda_proprieta", "is_auction")

# A room in a shared flat, not a whole flat (2026-10-24: Immobiliare
# 132737368, "Trilocale viale Col di Lana" at €800, −46 % vs nearby — the
# description says so). Applied to rental rows only; scoring leaves them
# out. Whole flats say "4 posti letto" or "ideale per due coinquilini", so
# only the room-let wordings count, and "no / non …" just before cancels.
_ROOM_LET_RX = re.compile(
    # A bed on offer — not "camera singola, con un posto letto" in a flat's rooms.
    r"\b(?:affitt\w*|offr\w*|disponibil\w*|liber[oa]|cerc\w*)\s+(?:un\s+|1\s+)?posto\s+letto\b"
    r"|\bposto\s+letto\s+in\s+(?:camera|stanza)\b"
    r"|\b(?:affitt(?:o|asi|iamo|ano)|si\s+affitta(?:no)?|offresi|offro|subaffitt\w*|cedo)\s+"
    r"(?:una\s+|la\s+|nostra\s+|mia\s+)?(?:bellissim\w+\s+|ampi\w+\s+|luminos\w+\s+|grande\s+)?"
    r"(?:stanz[ae]|camer[ae])\b(?!\s+da\s+letto)"
    r"|\b(?:stanza|camera)\s+(?:singola|doppia|matrimoniale)?\s*(?:in|all['’]interno\s+di)\s+"
    r"(?:un\s+|una\s+|ampio\s+|grande\s+|bellissimo\s+)?(?:appartamento|casa|trilocale|quadrilocale|bilocale)"
    r"\s+(?:condivis\w+|con\s+(?:altr\w+|\d|due|tre)\s)"
    # A shared flat as the ad's subject — at a line's start, not "the everyday
    # life of a casa condivisa" in a whole flat's pitch to flatmates.
    r"|^[^\n|]{0,60}\b(?:appartamento|loft)\s+(?:condivis\w+|in\s+condivisione)\b"
    r"|\bcerc(?:o|hiamo|asi|ano)\s+(?:un[ao]?\s+|\d\s+|due\s+)?(?:coinquilin\w+|ragazz[ae]|studentess\w+|student[ei])\b"
    r"|\b(?:stanza|camera)\s+in\s+affitto\b|\baffitto\s+(?:di\s+)?(?:stanz[ae]|camer[ae])\b", re.I | re.M)
_NEGATED_RX = re.compile(r"\b(?:no|non|niente|vietat\w+)\b[^.\n]{0,30}$", re.I)
RENT_ONLY_FLAGS = ("is_room_let", "text_says_studio")


def is_room_let(text: str) -> bool:
    text = text or ""
    return any(not _NEGATED_RX.search(text[max(0, m.start() - 40):m.start()])
               for m in _ROOM_LET_RX.finditer(text))


def says_studio(text: str) -> bool:
    """The listing's words call it a studio: "monolocale" and no other room
    word (Immobiliare 129426444, a "Bilocale" whose description reads
    "Proponiamo in locazione MONOLOCALE con cucina separata"). Same rule as
    Subito's form-vs-text check (fetch_subito)."""
    from fetch_subito import _STUDIO_RX, _MULTI_RX
    return bool(_STUDIO_RX.search(text or "")) and not _MULTI_RX.search(text or "")


def _room_check(text: str, description: str = "") -> dict:
    return {"is_room_let": is_room_let(text), "text_says_studio": says_studio(description),
            "room_checked": 1}


_mm_logged = False


def _log_multimedia_keys(mm: dict) -> None:
    """Once a run: what Immobiliare's page offers besides photos (where the
    floor plans live wasn't known on 2026-10-25)."""
    global _mm_logged
    if not _mm_logged and mm:
        _mm_logged = True
        print(f"  [details] immobiliare multimedia keys: {sorted(mm)}", flush=True)


# Bedrooms from a listing's words ("2 camere da letto", "camera
# matrimoniale" in a bilocale): Idealista pages and Subito texts don't give
# the number as a field. On Subito's private listings: found in 328 of 620.
_NUM_WORDS = {"una": 1, "un": 1, "due": 2, "tre": 3, "quattro": 4, "cinque": 5}
_BEDROOMS_RX = re.compile(r"\b(\d|una|due|tre|quattro|cinque)\s+(?:ampie\s+|grandi\s+|spaziose\s+)?camer[ae]\b"
                          r"(?!\s+(?:d'|di)\s*(?:albergo|hotel))", re.I)
_ONE_BEDROOM_RX = re.compile(r"\bcamera\s+(?:da\s+letto|matrimoniale)\b", re.I)


def bedrooms_from_text(text: str, rooms: int | None = None) -> int | None:
    m = _BEDROOMS_RX.search(text or "")
    if m:
        n = _NUM_WORDS.get(m.group(1).lower()) or int(m.group(1))
        if 1 <= n <= (rooms or 9):
            return n
    if rooms == 2 and _ONE_BEDROOM_RX.search(text or ""):
        return 1
    return None


def _not_a_flat_to_buy(text: str) -> dict:
    return {"is_nuda_proprieta": bool(_NUDA_RX.search(text or "")),
            "is_auction": bool(_AUCTION_RX.search(text or "")), "nuda_checked": 1}


# Idealista search cards only ever set these to True (keyword found in the
# snippet) — never False. A listing page's yes/no answer replaces them.
CARD_YES_ONLY = ("has_balcony", "has_parking", "furnished")

# ── Drip pacing (per source) ──────────────────────────────────────────────────
# Pace. 150 pages a day until 2026-10-17 (~40 days to read the visible
# listings once), then a fixed 10 every 8–15 min — a guess, never measured.
# Now the drip finds its own pace: it starts at DRIP_START_LEVEL, moves up a
# level after DRIP_STEP_UP_SEC without trouble, steps down when a third of
# a session fails, and on a block page halves its level and pauses (1 h,
# 6 h for a second block within 6 h) — just below the sites' limit instead
# of at it (a block also hits the user's own browsing from this IP).
DRIP_LEVELS = [          # (pages per browser session, minutes between sessions)
    (10, (8, 15)), (20, (4, 8)), (30, (3, 5)), (40, (2, 3)), (50, (1, 2)),
]
DRIP_START_LEVEL  = 1
DRIP_STEP_UP_SEC  = 2 * 3600
DRIP_PER_DAY      = 3000         # safety cap per source per day
DRIP_HOURS        = (0, 24)      # superseded by scan_window (night only, 2026-10-24)
DRIP_PAGE_GAP_SEC = (5, 10)      # seconds between pages in a session
DRIP_QUEUE_TTL    = 30 * 60      # rebuild the queue: new top listings jump in
PRIORITY_Z        = -0.8         # price_z at or below this → fetched first
NEW_DAYS          = 3            # first seen within this many days → next


# ── Cache I/O ─────────────────────────────────────────────────────────────────

# The big fields: what load_cache(slim=True) leaves out. build_queue, the
# Casa.it pass and api.py's scanner status only look at flags and dates.
SLIM_DROP = ("photos", "description", "floorplans")


def _dumps(entry: dict) -> str:
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":"))


_db_ready = False         # this process has set the store up (below)


def _db() -> sqlite3.Connection:
    """A connection to the store. WAL: readers never wait for a writer, and
    writers wait for each other (up to 60 s)."""
    global _db_ready
    if not _db_ready or DETAIL_JSON_PATH.exists():
        _setup()
        _db_ready = True
    con = sqlite3.connect(DETAIL_DB_PATH, timeout=60, isolation_level=None)
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _setup() -> None:
    """Create the table and, once, import the old JSON store — under a file
    lock: the processes that start together (api.py starts both daemons at
    once) would otherwise race to switch the file to WAL ("database is
    locked" at once, no waiting) and import it twice. Measured 2026-11-21."""
    with open(DETAIL_DB_PATH.with_name(DETAIL_DB_PATH.name + ".lock"), "w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        con = sqlite3.connect(DETAIL_DB_PATH, timeout=60, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS details (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            if not DETAIL_JSON_PATH.exists():
                return
            old = json.loads(DETAIL_JSON_PATH.read_text())
            con.execute("BEGIN IMMEDIATE")
            try:
                # OR IGNORE: a row already in the table is never older.
                con.executemany("INSERT OR IGNORE INTO details (id, data) VALUES (?, ?)",
                                ((str(k), _dumps(v)) for k, v in old.items()))
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
            os.replace(DETAIL_JSON_PATH, DETAIL_JSON_PATH.with_name(DETAIL_JSON_PATH.name + ".imported"))
            print(f"  [details] imported {len(old)} entries from {DETAIL_JSON_PATH.name} "
                  f"into {DETAIL_DB_PATH.name}", flush=True)
        finally:
            con.close()


def load_cache(slim: bool = False) -> dict:
    """{listing id: entry}. slim=True leaves SLIM_DROP out of the fields."""
    col = ("json_remove(data, " + ", ".join(f"'$.fields.{k}'" for k in SLIM_DROP) + ")") if slim else "data"
    try:
        con = _db()
        try:
            return {k: json.loads(v) for k, v in con.execute(f"SELECT id, {col} FROM details")}
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        print(f"  [details] cache unreadable ({type(exc).__name__}: {exc}) — treated as empty", flush=True)
        return {}


def save_entries(entries: dict) -> None:
    """Write {id: entry}, one row each (an entry replaces the listing's old one)."""
    if not entries:
        return
    rows = [(str(k), _dumps(v)) for k, v in entries.items()]
    con = _db()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT OR REPLACE INTO details (id, data) VALUES (?, ?)", rows)
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# ── Applying details to listings (called from scoring.score_all) ─────────────

def _condition_unknown(value) -> bool:
    from comps_engine import condition_group
    return condition_group({"condition": value}) == "unknown"


# Who placed the ad, from Idealista's listing page (parse_idealista_detail).
ADVERTISER_KEYS = ("agency_type", "agency_name")


def apply_details(listings: list, cache: dict | None = None) -> int:
    """Fill listing fields from the detail cache, then the costs the
    description gives (fetch_rentals.repair_costs). Returns rows touched."""
    from fetch_rentals import repair_costs
    cache = load_cache() if cache is None else cache
    n = _apply_cache(listings, cache) if cache else 0
    for l in listings:
        repair_costs(l)
    return n


def _apply_cache(listings: list, cache: dict) -> int:
    n = 0
    for l in listings:
        e = cache.get(str(l.get("id")))
        if not e:
            continue
        if e.get("gone"):
            # The site's own "no longer available" page — unless a scan saw
            # the listing again afterwards (relisted / search lag).
            if (e.get("fetched_at") or "") >= (l.get("last_seen_date") or ""):
                l["is_stale"] = True
                l["gone_checked"] = e.get("fetched_at")
            continue
        _apply_page_rent(l, e)
        for k, v in (e.get("fields") or {}).items():
            if v is None or k == "page_rent_mo":
                continue
            if k in SALE_ONLY_FLAGS:
                if v and l.get("source") in ("sale", "idealista_sale"):
                    l[k] = True          # the page says so, whatever the search card said
                continue
            if k in RENT_ONLY_FLAGS:
                if l.get("source") in ("immobiliare", "idealista", "casait"):
                    l[k] = bool(v)
                    if k == "text_says_studio" and v and (l.get("rooms") or 0) > 1:
                        l["rooms"] = 1           # the description over the search card's room count
                continue
            cur = l.get(k)
            if (cur is None
                    or (k in ADVERTISER_KEYS and not cur)      # Idealista's card leaves them ""
                    or (k == "bedrooms" and l.get("bedrooms_from") == "photos")
                    or (k in CARD_YES_ONLY and l.get("source") == "idealista")
                    or (k == "condition" and _condition_unknown(cur))
                    or (k == "photos" and len(v) > len(cur or []))
                    # Casa.it's search card cuts the description at ~400 characters.
                    or (k in ("description", "photo_count") and l.get("source") == "casait"
                        and (len(str(v)) > len(str(cur)) if k == "description" else v > (cur or 0)))):
                l[k] = v
        if (e.get("fields") or {}).get("bedrooms") is not None:
            l.pop("bedrooms_from", None)         # the page says how many
        l["detail_fetched_at"] = e.get("fetched_at")
        if l.get("days_on_market") is None and l.get("published_date"):
            try:
                l["days_on_market"] = (date.today() - date.fromisoformat(l["published_date"])).days
            except ValueError:
                pass
        n += 1
    return n


def _apply_page_rent(l: dict, e: dict) -> None:
    """The listing page's rent when the page was read after the search last
    showed the listing and the two differ — a price change our search
    can't see (above its cap) or hasn't seen yet. rent_from_card keeps what
    the card said."""
    pr = (e.get("fields") or {}).get("page_rent_mo")
    cur = l.get("rent_from_card") or l.get("rent_mo")
    if (not pr or not cur or l.get("source") not in ("immobiliare", "idealista")
            or (e.get("fetched_at") or "") <= (l.get("last_seen_date") or "")):
        return
    if abs(pr - cur) >= max(10, 0.01 * cur):
        l["rent_from_card"] = cur
        l["rent_mo"] = pr
        l["rent_page_checked"] = e.get("fetched_at")


# Same flat on both sites (comps_engine duplicate groups): copy what one copy
# knows into the other. Idealista card flags are not real answers.
TWIN_KEYS = ("condition", "heating_type", "energy_class", "year_built",
             "bathrooms", "has_balcony", "has_parking", "furnished",
             "is_external", "spese_condominiali")


def _has_real_value(l: dict, k: str) -> bool:
    v = l.get(k)
    if v is None:
        return False
    if k == "condition" and _condition_unknown(v):
        return False
    if k in CARD_YES_ONLY and l.get("source") == "idealista" and not l.get("detail_fetched_at"):
        return False
    return True


def fill_from_twins(pool: list, comps_index: dict) -> int:
    """Fill gaps from the listing's duplicates. Returns rows touched."""
    groups, group_of = comps_index.get("groups") or [], comps_index.get("group_of") or {}
    by_obj = {id(l): l for l in pool}
    n = 0
    from comps_engine import relist_chain
    for l in pool:
        g = group_of.get(id(l))
        twins = [by_obj[i] for i in groups[g] if i != id(l) and i in by_obj] if g is not None else []
        twins += relist_chain(l, comps_index)
        if not twins:
            continue
        filled = []
        for k in TWIN_KEYS:
            if _has_real_value(l, k):
                continue
            for t in twins:
                if _has_real_value(t, k):
                    l[k] = t[k]
                    filled.append(k)
                    break
        if filled:
            l["twin_filled"] = filled
            n += 1
    return n


def stamp_relistings(listings: list, pool: list, comps_index: dict) -> int:
    """relisted_from_rent / _date / _id: the same flat was listed before at
    another rent and that listing is gone (comps_engine relisting links:
    same rooms/size/floor/building/street, one after the other). Cleared on
    every run so a stale stamp never survives. Returns the count."""
    prev = comps_index.get("relist_prev") or {}
    n = 0
    for l in listings:
        l["relisted_from_rent"] = l["relisted_from_date"] = l["relisted_from_id"] = None
        if l.get("is_stale") or not l.get("rent_mo"):
            continue
        before = [m for m in prev.get(id(l), []) if m.get("rent_mo") and m["rent_mo"] != l["rent_mo"]]
        if before:
            p = max(before, key=lambda m: m.get("last_seen_date") or "")
            l["relisted_from_rent"] = p["rent_mo"]
            l["relisted_from_date"] = p.get("last_seen_date")
            l["relisted_from_id"] = str(p["id"])
            n += 1
    return n


def stamp_dup_groups(listings: list, pool: list, comps_index: dict) -> int:
    """dup_group: the same flat listed more than once — on two sites, or by
    two agencies (comps_engine duplicate groups: same rent, m², rooms and
    floor within DUP_MAX_M). The dashboard shows one card per group (2026-10-18:
    1,484 Immobiliare–Idealista pairs were two cards). The key is the lowest
    listing id of the group, so it stays put across runs. Returns how many
    of `listings` are in a group.
    ad_since: the latest publication date among the flat's live copies — only
    Immobiliare and Subito state one, so an Idealista copy takes its twin's
    (focus_areas.old_ad)."""
    group_of = comps_index.get("group_of") or {}
    members: dict = {}
    for l in pool:
        g = group_of.get(id(l))
        if g is not None:
            members.setdefault(g, []).append(l)
    n = 0
    for l in listings:
        g = group_of.get(id(l))
        copies = members.get(g, ()) if g is not None else ()
        l["dup_group"] = min(str(x.get("id")) for x in copies) if len(copies) > 1 else None
        l["ad_since"] = max((str(x["published_date"])[:10] for x in (l, *copies)
                             if x.get("published_date") and (x is l or not x.get("is_stale"))), default=None)
        n += l["dup_group"] is not None
    return n


# ── Parsing listing pages ─────────────────────────────────────────────────────

def _contract_type(value) -> str | None:
    s = str(value or "").lower()
    if not s:
        return None
    for pat, label in ((r"4\s*\+\s*4", "4+4"), (r"3\s*\+\s*2", "3+2"),
                       (r"transitori", "transitorio"), (r"student", "studenti")):
        if re.search(pat, s):
            return label
    return None


def parse_immobiliare_detail(next_data: dict) -> dict | None:
    """Fields from an Immobiliare listing page's __NEXT_DATA__."""
    from fetch_rentals import parse_rental
    try:
        re_data = next_data["props"]["pageProps"]["detailData"]["realEstate"]
    except (KeyError, TypeError):
        return None
    parsed = parse_rental({"realEstate": re_data}) or {}
    props = re_data.get("properties") or [{}]
    prop = (props[0] if isinstance(props, list) else props) or {}
    fields = {k: parsed.get(k) for k in DETAIL_KEYS if parsed.get(k) is not None}
    # The rent the page asks now: the search card can be days old, or gone
    # from our search altogether (2026-12-13: Via Mantova 17 at EUR 1,050 on
    # the card, EUR 3,100 on the page — above the search's EUR 3,000 cap).
    if parsed.get("rent_mo"):
        fields["page_rent_mo"] = parsed["rent_mo"]
    fields["contract_type"] = _contract_type(re_data.get("contractValue"))
    fields["availability"] = (str(prop.get("availability")).strip().lower()
                              if prop.get("availability") else None)
    # The full gallery (search results carry 8) — photo_eval.py reads it.
    from fetch_rentals import parse_photo_urls
    raw = (prop.get("multimedia") or {}).get("photos") or (re_data.get("multimedia") or {}).get("photos")
    gallery = parse_photo_urls(raw, cap=50)          # 20 until 2026-10-25: Sonnet now sees them all
    if len(gallery) > 8:
        fields["photos"] = gallery
    # The floor plan and the description (kept since 2026-10-25): they tell a
    # "bilocale" with no bedroom apart (photo_eval reads both).
    mm = {**(re_data.get("multimedia") or {}), **(prop.get("multimedia") or {})}
    _log_multimedia_keys(mm)
    plans = [u for k, v in mm.items() if "plan" in k.lower() and isinstance(v, list)
             for u in parse_photo_urls(v, cap=4)]
    if plans:
        fields["floorplans"] = plans[:4]
    desc = prop.get("description") or re_data.get("description")
    if desc:
        fields["description"] = str(desc)[:3000]
    fields["costs_read"] = 1     # heating / deposit / included parsed since 2026-10-17
    typology = prop.get("typology") or re_data.get("typology") or {}
    fields.update(_not_a_flat_to_buy(" | ".join(str(x or "") for x in (
        re_data.get("title"), re_data.get("contractValue"), re_data.get("contract"),
        typology.get("name") if isinstance(typology, dict) else typology,
        prop.get("description") or re_data.get("description")))))
    fields.update(_room_check(" | ".join(str(x or "") for x in (
        re_data.get("title"), prop.get("description") or re_data.get("description"))),
        str(prop.get("description") or re_data.get("description") or "")))
    return {k: v for k, v in fields.items() if v is not None}


# Idealista energy icons: icon-energy-c-1 … c-7 = A … G (c-7 seen with
# 272 kWh/m²·year, which is class G territory). Letter suffixes are kept as is.
_IDEALISTA_ENERGY = {str(i): c for i, c in enumerate("ABCDEFG", start=1)}

_IDEALISTA_EXTRACT_JS = r"""JSON.stringify({
  title: document.title || '',
  // "1.200 €/mese" — the rent the page asks now (the search card can be old).
  price: ((document.querySelector('.info-data-price') || {}).innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60),
  head: (document.body ? document.body.innerText : '').slice(0, 4000),
  features: Array.from(document.querySelectorAll('.details-property_features li')).map(e => e.innerText.trim()),
  energy: (document.querySelector('.details-property_features [class*="icon-energy-"]') || {}).className || '',
  comment: ((document.querySelector('.comment') || {}).innerText || '').slice(0, 4000),
  // "Spese condominiali: 160 €/mese", "Cauzione di 3 mesi" — on every page.
  priceBox: Array.from(document.querySelectorAll('.price-features__container .flex-feature'))
                 .map(e => (e.innerText || '').replace(/\s+/g, ' ').trim()),
  // Who placed the ad: "Professionista Italservizi Web srl" or "Privato".
  // The search card can't tell: a small agency has no logo either.
  advertiser: ((document.querySelector('.professional-name') || {}).innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120),
  contactBox: ((document.querySelector('.contact-data-container') || {}).innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300),
  photos: (() => {
    // The whole gallery sits in one inline script (multimediaCarrousel /
    // fullScreenGalleryPics); the DOM holds only the first picture or two.
    const rx = /https?:\/\/img\d?\.idealista\.it\/[^"'\s<>)]+?image\.master\/[^"'\s<>)]+?\.(?:jpg|webp)/g;
    const script = Array.from(document.scripts).map(x => (x.textContent || '').replace(/\\\//g, '/'))
                        .find(t => t.includes('multimediaCarrousel') || t.includes('fullScreenGalleryPics'));
    const dom = Array.from(document.querySelectorAll('.detail-image img, .main-image img, picture img'))
                     .map(i => i.getAttribute('data-ondemand-img') || i.getAttribute('data-src') || i.src)
                     .filter(Boolean);
    const out = [], seen = new Set();
    for (const u of ((script && script.match(rx)) || []).concat(dom)) {
      const k = (u.match(/image\.master\/(.+?)\.(?:jpg|webp)/) || [null, u])[1];
      if (!seen.has(k)) { seen.add(k); out.push(u); }
    }
    return out.slice(0, 40);
  })()
})"""

_RENOVATED_ADVERB = re.compile(
    r"\b(complet|total|interament|integralment|recentement|appena|finement|nuovament)\w*\s+"
    r"(?:e\s+\w+\s+)?ristrutturat[oa]\b", re.I)
_RENOVATED_FLAT = re.compile(
    r"\b(appartamento|immobile|bilocale|trilocale|quadrilocale|monolocale|attico|loft)\b"
    r"[^.]{0,40}\bristrutturat[oa]\b", re.I)


def _says_renovated(text: str) -> bool:
    """The whole flat renovated — not "bagno ristrutturato" or "da ristrutturare"."""
    for m in list(_RENOVATED_ADVERB.finditer(text)) + list(_RENOVATED_FLAT.finditer(text)):
        before = text[max(0, m.start() - 25):m.start()].lower()
        if re.search(r"\b(bagn[oi]|cucina)\b", before + m.group(0).lower().split("ristruttur")[0]):
            continue
        return True
    return False


def parse_idealista_detail(page: dict) -> dict:
    """Fields from the listing page's feature list + description."""
    from fetch_rentals import _parse_condo_from_description
    feats = [f.lower() for f in page.get("features") or []]
    text = " | ".join(feats)
    comment = page.get("comment") or ""
    out: dict = {}

    m = re.search(r"(\d{1,3}(?:\.\d{3})*|\d+)\s*€\s*/\s*mese", page.get("price") or "")
    if m:
        out["page_rent_mo"] = int(m.group(1).replace(".", ""))

    adv, box = page.get("advertiser") or "", page.get("contactBox") or ""
    if re.match(r"privat", adv, re.I) or (not adv and re.search(r"\bprivato\b", box, re.I)):
        out["agency_type"] = "user"              # Immobiliare's word for a private advertiser
        out["advertiser_checked"] = 1
    elif adv:
        out["agency_type"] = "agency"
        out["advertiser_checked"] = 1
        name = re.sub(r"^professionista\s*", "", adv, flags=re.I).strip()
        if name:
            out["agency_name"] = name

    m = re.search(r"(\d+)\s+bagn", text)
    if m:
        out["bathrooms"] = int(m.group(1))
    out["has_balcony"] = any(re.search(r"\b(balcon|terrazz)", f) for f in feats)
    out["has_parking"] = any(re.search(r"\b(box|garage|posto auto|parcheggio)", f) for f in feats)
    if any(re.search(r"\bnon (ammobiliato|arredato)", f) for f in feats):
        out["furnished"] = False
    elif any(re.search(r"\b(ammobiliato|arredato)", f) for f in feats):
        out["furnished"] = True
    if any(f.strip() in ("esterno", "esposizione esterna") for f in feats):
        out["is_external"] = True
    elif any(f.strip() in ("interno", "esposizione interna") for f in feats):
        out["is_external"] = False
    m = re.search(r"costruito nel (\d{4})", text)
    if m:
        out["year_built"] = int(m.group(1))
    if re.search(r"riscaldamento autonomo", text):
        out["heating_type"] = "autonomous"
    elif re.search(r"riscaldamento centralizzato", text):
        out["heating_type"] = "centralised"
    elif re.search(r"senza riscaldamento|non dispone di riscaldamento", text):
        out["heating_type"] = "none"
    if any("aria condizionata" in f for f in feats):
        out["air_conditioning"] = True

    # Idealista has three states only; "buono stato" also covers renovated
    # flats, so it maps to renovated only when the description says so and
    # otherwise stays undetermined for the benchmark (comps_engine
    # condition_group → 'unknown').
    if "nuova costruzione" in text:
        out["condition"] = "Nuovo / In costruzione"
    elif "da ristrutturare" in text:
        out["condition"] = "Da ristrutturare"
    elif "buono stato" in text:
        out["condition"] = ("Ottimo / Ristrutturato" if _says_renovated(comment)
                            else "Buono stato (Idealista)")

    m = re.search(r"icon-energy-c-(\w+)", page.get("energy") or "")
    if m:
        out["energy_class"] = _IDEALISTA_ENERGY.get(m.group(1), m.group(1).upper())

    box = " | ".join(page.get("priceBox") or [])
    m = re.search(r"spese condominiali:?\s*([\d.]+)\s*€", box, re.I)
    fee = int(m.group(1).replace(".", "")) if m else _parse_condo_from_description(comment)
    if fee:
        out["spese_condominiali"] = fee
    from fetch_rentals import condo_included
    if (re.search(r"spese condominiali:?\s*inclus", box, re.I)
            or (not fee and condo_included(comment))):
        out["condo_included"] = True
    m = re.search(r"cauzione di (\d+) mes", box, re.I)
    if m:
        out["deposit_months"] = int(m.group(1))
    else:
        m = re.search(r"cauzione:?\s*([\d.]+)\s*€", box, re.I)
        if m:
            out["deposit_eur"] = int(m.group(1).replace(".", ""))
    photos = page.get("photos")
    if isinstance(photos, list):
        # The gallery (search cards carry one photo) — photo_eval.py reads it.
        gallery = [u for u in photos if isinstance(u, str) and "image.master" in u]
        out["photo_count"] = len(gallery) or len(photos)
        # Read from the page script since 2026-10-17; before, only the 1–2
        # pictures in the DOM — build_queue fetches those listings again.
        out["gallery_read"] = 1
        if gallery:
            out["photos"] = gallery[:50]
    elif photos:
        out["photo_count"] = int(photos)
    out["costs_read"] = 1        # price box (condo, deposit) read since 2026-10-17
    out.update(_not_a_flat_to_buy(" | ".join([page.get("title") or "", text, comment])))
    out.update(_room_check(" | ".join([page.get("title") or "", comment]), comment))
    if comment:
        out["description"] = comment[:3000]
    beds = bedrooms_from_text(text + " | " + comment)
    if beds:
        out["bedrooms"] = beds
    return out


# ── Priority queue ────────────────────────────────────────────────────────────

def build_queue(source: str, cache: dict | None = None,
                rentals_path: Path = RENTALS_PATH) -> list:
    """[(id, url)] still to fetch for `source`, most useful first: every
    listing in a focus area (focus_areas.json — where the user is searching:
    each needs its real monthly cost), then listings at photo_eval's bar
    (score ≥ MIN_SCORE, or Hidden Gem); both only while their page wasn't
    read since costs are parsed (and, on Idealista, the full gallery), best
    first — with the sales of the chosen sale areas (sales_scan.py: condo
    fees, gallery) right after the focus areas. Then, postponed: possible
    deals (price_z ≤ PRIORITY_Z, lowest first), listings first seen in the
    last NEW_DAYS days, the rest."""
    cache = load_cache(slim=True) if cache is None else cache
    try:
        rows = json.loads(rentals_path.read_text())
    except (OSError, ValueError):
        return []
    try:
        from photo_eval import MIN_SCORE as top_score
    except Exception:
        top_score = 75
    try:
        from focus_areas import in_focus, tier_rank
    except Exception:
        in_focus, tier_rank = (lambda l: False), (lambda l: 2)
    today = date.today()
    focus, suspect, top, deals, new, rest, adv = [], [], [], [], [], [], []
    missed = []
    for l in rows:
        if (l.get("source") or "immobiliare") != source:
            continue
        if l.get("is_stale") or l.get("excluded") or not l.get("url"):
            continue
        lid = str(l.get("id"))
        entry = cache.get(lid) or {}
        f = entry.get("fields") or {}
        # In the user's zones but not in the last complete sweep of its area:
        # removed, or its price changed (above our search's cap). Its page
        # says which — read once after the miss, zone A then B (2026-12-13).
        if (l.get("missed_sweeps") and l.get("source") in ("immobiliare", "idealista") and in_focus(l)
                and (entry.get("fetched_at") or "") <= (l.get("last_seen_date") or "")):
            missed.append(((tier_rank(l), -(l.get("score_total") or 0)), (lid, l["url"])))
            continue
        # A suspect price read before the room-let check: most likely a room
        # in a shared flat — read again first (~160 pages).
        if entry and not entry.get("gone") and l.get("price_suspect") and not f.get("room_checked"):
            suspect.append((l.get("price_z") or 0, (lid, l["url"])))
            continue
        # No agency name on the card: a private landlord or a small agency
        # without a logo — only the page says which (the "Private" filter).
        if (source == "idealista" and not l.get("agency_name") and not entry.get("gone")
                and not f.get("advertiser_checked")):
            if in_focus(l):              # zone A before B, then best score
                focus.append(((tier_rank(l), -(l.get("score_total") or 0)), (lid, l["url"])))
            else:
                adv.append((-(l.get("score_total") or 0), (lid, l["url"])))
            continue
        if not entry.get("gone") and not (f.get("costs_read") and f.get("room_checked")):
            if in_focus(l):
                focus.append(((tier_rank(l), -(l.get("score_total") or 0)), (lid, l["url"])))
                continue
            if (l.get("score_total") or 0) >= top_score or l.get("hidden_gem"):
                top.append((-(l.get("score_total") or 0), (lid, l["url"])))
                continue
        if lid in cache or (source == "immobiliare" and l.get("detail_fetched_at")):
            continue
        z = l.get("price_z")
        try:
            age = (today - date.fromisoformat(l.get("first_seen_date") or "")).days
        except ValueError:
            age = 999
        item = (str(l["id"]), l["url"])
        if z is not None and z <= PRIORITY_Z:
            deals.append((z, item))
        elif age <= NEW_DAYS:
            new.append((age, item))
        else:
            rest.append((z if z is not None else 9, item))
    sales = []
    for l in _sale_rows(SALES_PATH) + _sale_rows(SEA_SALES_PATH):
        if l.get("source") != SALE_SOURCE.get(source) or l.get("is_stale") or l.get("excluded") or not l.get("url"):
            continue
        entry = cache.get(str(l.get("id"))) or {}
        f = entry.get("fields") or {}
        # Read again when read before the nuda proprietà / auction check.
        if not entry.get("gone") and not (f.get("costs_read") and f.get("nuda_checked")):
            sales.append((-(l.get("score_total") or 0), (str(l["id"]), l["url"])))
    return ([i for _, i in sorted(missed)] + [i for _, i in sorted(suspect)] + [i for _, i in sorted(focus)]
            + [i for _, i in sorted(sales)]
            + [i for _, i in sorted(top)] + [i for _, i in sorted(deals)] + [i for _, i in sorted(adv)]
            + [i for _, i in sorted(new)] + [i for _, i in sorted(rest)])


# ── Fetching ──────────────────────────────────────────────────────────────────

_GONE_RX = re.compile(r"non è più (disponibile|pubblicato)|non è presente sul nostro sito", re.I)
# Idealista's bot check says "Verifica del dispositivo…" (2026-10-17/18:
# not matched, so ~240 blocked pages counted as plain failures overnight).
_BLOCK_RX = re.compile(r"captcha|datadome|accesso .{0,20}limitat|temporaneamente (bloccat|limitat|restrict)"
                       r"|access is temporarily restricted|verifica di essere|verifica del dispositivo"
                       r"|verifying (your )?device|device verification|sei un robot|are you a robot", re.I)

_PAGE_STATE_JS = r"""JSON.stringify({
  title: document.title || '',
  text: (document.body ? document.body.innerText : '').slice(0, 4000),
  next: window.__NEXT_DATA__ || null
})"""


async def _fetch_one(browser, source: str, lid: str, url: str) -> tuple[str, dict | None]:
    """→ ("ok", fields) | ("gone", None) | ("blocked", None) | ("error", None).
    "gone" only on the sites' own removed-listing notice; anything
    unrecognised is an error and the listing is retried another day."""
    from browser_session import timed
    tab = await browser.get(url)
    await asyncio.sleep(random.uniform(2.5, 4.5))
    if source == "immobiliare":
        raw = await timed(tab.evaluate(_PAGE_STATE_JS), what="read detail page")
        st = json.loads(raw) if raw else {}
        if st.get("next"):
            fields = parse_immobiliare_detail(st["next"])
            if fields is not None:
                return "ok", fields
        text = st.get("title", "") + " " + st.get("text", "")
        if _GONE_RX.search(text):
            return "gone", None
        return ("blocked", None) if _BLOCK_RX.search(text) else ("error", None)
    raw = await timed(tab.evaluate(_IDEALISTA_EXTRACT_JS), what="read idealista detail")
    page = json.loads(raw) if raw else {}
    if page.get("features"):
        return "ok", parse_idealista_detail(page)
    text = page.get("title", "") + " " + page.get("head", "")
    if _GONE_RX.search(text):
        return "gone", None
    return ("blocked", None) if _BLOCK_RX.search(text) else ("error", None)


async def fetch_batch(source: str, items: list, log=print) -> dict:
    """Fetch listing pages with one browser session. Returns stats."""
    from browser_session import BrowserSession, PageTimeout
    stats = {"ok": 0, "gone": 0, "error": 0, "blocked": False}
    if not items:
        return stats
    browser = BrowserSession(source, background=True)   # runs all day: keep it out of sight
    await browser.start()
    entries: dict = {}
    try:
        for i, (lid, url) in enumerate(items):
            if i:
                await asyncio.sleep(random.uniform(*DRIP_PAGE_GAP_SEC))
            try:
                status, fields = await _fetch_one(browser, source, lid, url)
            except PageTimeout:
                await browser.restart()
                stats["error"] += 1
                continue
            except Exception:
                stats["error"] += 1
                continue
            if status == "blocked":
                stats["blocked"] = True
                break
            if status == "error":
                stats["error"] += 1
                continue
            today = str(date.today())
            if status == "gone":
                entries[lid] = {"gone": True, "fetched_at": today, "source": source}
                stats["gone"] += 1
            elif status == "ok":
                entries[lid] = {"fields": fields, "fetched_at": today, "source": source}
                stats["ok"] += 1
    finally:
        browser.stop()
        save_entries(entries)
    return stats


# Per source, across drip_until calls: the spread scan calls it between
# slots (~18 times a day), and a fresh count each time would lift the
# DRIP_PER_DAY cap and forget a block. Kept on disk too (the status file's
# "state"): a daemon restart used to reset the day's count, drop the level
# to the start and forget a block pause — on 2026-10-18 Idealista blocked at
# 13:37 (pause 1 h), the 13:44 restart sent it straight back and 17 of 20
# pages failed at 13:49.
_DRIP_STATE: dict = {}


def _drip_status_path(source: str) -> Path:
    return BASE_DIR / f".drip_status_{source}.json"


def _sale_rows(path: Path) -> list:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return []


def _any_sale(items: list, path: Path = SALES_PATH) -> bool:
    ids = {str(l.get("id")) for l in _sale_rows(path)}
    return any(str(lid) in ids for lid, _ in items)


def _load_drip_state(source: str) -> dict:
    """The drip state a previous process left in the status file."""
    st = {"day": date.today(), "done": 0, "blocked_until": 0.0, "level": DRIP_START_LEVEL,
          "changed": time.time(), "last_block": 0.0, "last": None}
    path = _drip_status_path(source)
    try:
        saved = json.loads(path.read_text())
        written = date.fromtimestamp(path.stat().st_mtime)
    except (OSError, ValueError):
        return st
    s = saved.get("state") or {}
    level = s.get("level", saved.get("level"))
    if isinstance(level, int) and 0 <= level < len(DRIP_LEVELS):
        st["level"] = level
    st["changed"] = float(s.get("changed") or st["changed"])
    st["last_block"] = float(s.get("last_block") or 0)
    st["last"] = saved.get("last")
    if s.get("blocked_until"):
        st["blocked_until"] = float(s["blocked_until"])
    elif saved.get("paused_until"):          # a status file from before "state"
        try:
            st["blocked_until"] = datetime.fromisoformat(saved["paused_until"]).timestamp()
        except ValueError:
            pass
    if (s.get("day") or written.isoformat()) == date.today().isoformat():
        st["done"] = int(s.get("done", saved.get("done_today")) or 0)
    return st


def drip_until(source: str, deadline: float, log=print, after_batch=None) -> None:
    """Drip listing pages for `source` until wall-clock `deadline`, then
    return (the caller's next slot is due). Sleeps like sleep_until in
    between, so a laptop that slept through the night catches up on wake.
    after_batch(): called after each session (photo reading)."""
    if source not in _DRIP_STATE:
        _DRIP_STATE[source] = _load_drip_state(source)
    st = _DRIP_STATE[source]
    queue: list = []
    built_at = 0.0
    next_batch = time.time() + random.uniform(30, 90)
    while deadline - time.time() > 0:
        now = datetime.now()
        if date.today() != st["day"]:
            st["day"], st["done"] = date.today(), 0
        import scan_window
        if time.time() < scan_window.paused_until(source):
            return                             # the whole site is paused (scan_window.pause)
        eligible = (scan_window.in_window(now)
                    and st["done"] < DRIP_PER_DAY and time.time() >= st["blocked_until"])
        if eligible and time.time() >= next_batch:
            if time.time() - built_at > DRIP_QUEUE_TTL or not queue:
                queue, built_at = build_queue(source), time.time()
            size, gap_min = DRIP_LEVELS[st["level"]]
            take = queue[:min(size, DRIP_PER_DAY - st["done"])]
            queue = queue[len(take):]
            if take:
                try:
                    stats = asyncio.run(fetch_batch(source, take, log))
                except Exception as exc:
                    stats = {"ok": 0, "gone": 0, "error": len(take), "blocked": False}
                    log(f"[details] {source}: batch failed ({type(exc).__name__}: {exc})")
                st["done"] += len(take)
                _pace(source, st, stats, len(take), log)
                # Sale pages read: apply them now (condo fees, nuda proprietà,
                # auctions) instead of at the next sales sweep, up to 4 h later.
                if stats["ok"] and _any_sale(take):
                    try:
                        from sales_scan import rescore_sales
                        rescore_sales(log)
                    except Exception as exc:
                        log(f"[details] sales rescore failed: {exc}")
                if stats["ok"] and _any_sale(take, SEA_SALES_PATH):
                    try:
                        import sea_sales
                        sea_sales.rescore(log)
                    except Exception as exc:
                        log(f"[details] La Maddalena rescore failed: {exc}")
                st["last"] = {"at": now.isoformat(timespec="seconds"), "pages": len(take),
                              **{k: stats[k] for k in ("ok", "gone", "error", "blocked")}}
                _write_drip_status(source, st, len(queue))
                if after_batch and not stats["blocked"]:
                    try:
                        after_batch()
                    except Exception as exc:
                        log(f"[details] after-batch step failed: {exc}")
            next_batch = time.time() + random.uniform(*DRIP_LEVELS[st["level"]][1]) * 60
        wait = 60.0
        if eligible:
            wait = min(wait, max(1.0, next_batch - time.time()))
        time.sleep(max(1.0, min(wait, deadline - time.time())))


def _pace(source: str, st: dict, stats: dict, n: int, log) -> None:
    """Move the drip's level after a session (see DRIP_LEVELS)."""
    now = time.time()
    # A whole session failing is a block whatever the page said: overnight
    # on 2026-10-18 Idealista failed 10/10 sessions for ~5 h and the drip
    # kept retrying every 5–20 min at its lowest level.
    if stats["blocked"] or (n >= 3 and stats["error"] >= n):
        stats["blocked"] = True
        pause = 6 * 3600 if now - st["last_block"] < 6 * 3600 else 3600
        st["level"], st["changed"], st["last_block"] = st["level"] // 2, now, now
        st["blocked_until"] = now + pause
        log(f"[details] {source}: blocked — pausing {pause // 3600} h, level {st['level']}")
        # The whole site, not just its listing pages: zone and discover
        # searches from the same IP keep the block going.
        import scan_window
        scan_window.pause(source, datetime.fromtimestamp(now + pause), "listing pages blocked", log)
        return
    if n and stats["error"] >= max(2, n / 3):
        st["level"], st["changed"] = max(0, st["level"] - 1), now
        log(f"[details] {source}: {stats['error']}/{n} failed — slowing to level {st['level']}")
    elif now - st["changed"] >= DRIP_STEP_UP_SEC and st["level"] < len(DRIP_LEVELS) - 1:
        st["level"], st["changed"] = st["level"] + 1, now
        log(f"[details] {source}: no trouble for {DRIP_STEP_UP_SEC // 3600} h — up to level {st['level']}")
    log(f"[details] {source}: {stats['ok']} ok, {stats['gone']} gone, {stats['error']} failed · "
        f"{st['done']} today · level {st['level']} ({DRIP_LEVELS[st['level']][0]} per session)")


def _write_drip_status(source: str, st: dict, queued: int) -> None:
    """For the dashboard (api.py _pipeline_status)."""
    size, gap = DRIP_LEVELS[st["level"]]
    per_hour = round(60 / (sum(gap) / 2 + size * sum(DRIP_PAGE_GAP_SEC) / 2 / 60) * size)
    try:
        _drip_status_path(source).write_text(json.dumps({
            "last": st["last"], "done_today": st["done"], "level": st["level"],
            "levels": len(DRIP_LEVELS), "per_session": size, "per_hour": per_hour,
            "paused_until": (datetime.fromtimestamp(st["blocked_until"]).isoformat(timespec="minutes")
                             if st["blocked_until"] > time.time() else None),
            "queued": queued,
            "state": {"day": st["day"].isoformat(), "done": st["done"], "level": st["level"],
                      "changed": st["changed"], "last_block": st["last_block"],
                      "blocked_until": st["blocked_until"]}}))
    except OSError:
        pass
