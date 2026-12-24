"""Areas the user is searching right now (focus_areas.json): their listings
get their listing page (costs) and photos read before everything else
(listing_details.build_queue, photo_eval.cmd_select).

Two tiers since 2026-12-13 ("core" in the file): zone A is within a few
minutes on foot of the places the user loves most (Corso Genova at Via
Conca del Naviglio, Crocetta, Porta Romana at Via Crema/Piacenza); zone B is the rest of the areas. Both
are "in focus"; A goes first."""
from __future__ import annotations

import json
import math
import re
from datetime import date
from pathlib import Path

import data_dir

# In dashboard/ since 2026-10-31: the dashboard's "My zones" filter reads it too
# (Cloudflare publishes only that folder; the repository is public anyway).
PATH = Path(__file__).resolve().parent / "dashboard" / "focus_areas.json"
_cache: tuple | None = None   # (mtime, compiled areas, core)


def _load() -> tuple:
    global _cache
    try:
        mtime = PATH.stat().st_mtime
    except OSError:
        return [], {}
    if _cache is None or _cache[0] != mtime:
        try:
            d = json.loads(PATH.read_text())
        except (OSError, ValueError):
            d = {}
        raw = d.get("areas") or []
        _cache = (mtime, [(re.compile(a["label"], re.I) if a.get("label") else None,
                           tuple(a["center"]) if a.get("center") else None,
                           float(a.get("radius_m") or 0),
                           [tuple(p) for p in a.get("polygon") or []]) for a in raw],
                  d.get("core") or {})
    return _cache[1], _cache[2]


def _areas() -> list:
    return _load()[0]


def core() -> dict:
    """focus_areas.json "core": walk_min, detour, m_per_min, hearts."""
    return _load()[1]


def _in_polygon(lat: float, lon: float, poly: list) -> bool:
    """Ray casting over [lat, lon] corners — an area drawn street by street
    (2026-10-31: Cadore–Montenero up to Piazzale Libia, short of Lodi TIBB)."""
    inside = False
    for i in range(len(poly)):
        (y1, x1), (y2, x2) = poly[i], poly[i - 1]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _dist_m(a: tuple, b: tuple) -> float:
    r = math.pi / 180
    x = (b[1] - a[1]) * r * math.cos((a[0] + b[0]) / 2 * r)
    return 6371000 * math.hypot(x, (b[0] - a[0]) * r)


def _dist_line_m(p: tuple, a: tuple, b: tuple) -> float:
    """Metres from p to the segment a–b (a street), flat-earth — fine at
    city scale."""
    r = math.pi / 180
    k = math.cos(a[0] * r)
    ax, ay, bx, by, px, py = a[1] * k, a[0], b[1] * k, b[0], p[1] * k, p[0]
    dx, dy = bx - ax, by - ay
    t = 0.0 if not (dx or dy) else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return _dist_m(p, (ay + t * dy, (ax + t * dx) / k))


def walk(l: dict) -> "tuple[float, str] | None":
    """(minutes on foot, heart name) to the nearest heart of zone A, or
    None without coordinates or hearts."""
    c = core()
    lat, lon = l.get("latitude"), l.get("longitude")
    if not c.get("hearts") or not lat or not lon:
        return None
    try:
        p = (float(lat), float(lon))
    except (TypeError, ValueError):
        return None
    best = None
    for h in c["hearts"]:
        if h.get("line"):
            m = _dist_line_m(p, tuple(h["line"][0]), tuple(h["line"][-1]))
        elif h.get("point"):
            m = _dist_m(p, tuple(h["point"]))
        else:
            continue
        if best is None or m < best[0]:
            best = (m, h.get("name") or "")
    if best is None:
        return None
    return best[0] * float(c.get("detour") or 1.3) / float(c.get("m_per_min") or 80), best[1]


def tier(l: dict) -> "str | None":
    """"A" within walk_min minutes of a heart, "B" elsewhere in the focus
    areas, None outside both. A pin that is only the middle of a
    neighbourhood or a metro stop never makes an A: Idealista's "Navigli -
    Porta Genova" is pinned 2 minutes from Conca del Naviglio, and 1 of its
    210 ads with a house number is in zone A (2026-12-24).
    Past max_min minutes from every heart it is neither, whatever the site
    calls the place: "Solari" reaches Piazza Napoli, 30 minutes away
    (2026-12-24, the user: "massimo 20 minuti, se no è troppo lontano")."""
    w = walk(l)
    if w is not None and w[0] > float(core().get("max_min") or 9e9):
        return None
    if w is not None and w[0] <= float(core().get("walk_min") or 0):
        return "B" if place_kind(l) in ("zone", "metro") else "A"
    return "B" if _in_areas(l) else None


def tier_rank(l: dict) -> int:
    """0 for zone A, 1 for B, 2 outside — a sort key."""
    return {"A": 0, "B": 1}.get(tier(l), 2)


def in_focus(l: dict) -> bool:
    """Zone A or B."""
    return tier(l) is not None


def _in_areas(l: dict) -> bool:
    """The listing's neighbourhood matches a focus area's label, or it lies
    within that area's radius or polygon."""
    nb = l.get("neighbourhood") or ""
    lat, lon = l.get("latitude"), l.get("longitude")
    for label, center, radius, poly in _areas():
        if label and label.search(nb):
            return True
        if poly and lat and lon:
            try:
                if _in_polygon(float(lat), float(lon), poly):
                    return True
            except (TypeError, ValueError):
                pass
        if center and radius and lat and lon:
            try:
                if _dist_m(center, (float(lat), float(lon))) <= radius:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def criteria() -> dict:
    try:
        return json.loads(PATH.read_text()).get("criteria") or {}
    except (OSError, ValueError):
        return {}


def raised_ground(l: dict) -> bool:
    """A piano rialzato: a few steps up from the street, not a first floor —
    though the sites count it as floor 1 (2026-12-24, the user: it doesn't
    count as one). Same test as the dashboard (shell.js isRaised)."""
    return ("rialzat" in f"{l.get('floor_label') or ''} {l.get('floor') or ''}".lower()
            or str(l.get("floor") or "").strip().upper() == "R")


def place_kind(l: dict) -> str:
    """How well the pin is known: "exact"; "about" — the street without its
    number, or the site's own rough pin (median 100–140 m off, up to 700 on a
    long street); "zone" — the middle of a neighbourhood; "metro" — the stop
    the text names. Immobiliare draws its own map: exact. Idealista's titles
    tell a zone ("Bilocale a Corso Genova") from a street ("Bilocale in
    Corso Genova"). Same rule as the dashboard (shell.js placeKind)."""
    from geo_index import split_address
    g, src, address = l.get("geo_precision"), str(l.get("source") or ""), l.get("address") or ""
    if g in ("zone", "metro"):
        return g
    if g == "civico" or split_address(address)[1]:
        return "exact"
    if g in ("street", "near"):
        return "about"
    if src.startswith("idealista"):
        return "zone" if address and f" a {address}" in (l.get("title") or "") else "about"
    return "about" if src == "casait" else "exact"


def old_ad(l: dict, c: dict | None = None) -> "str | None":
    """The date an ad has been online since, when that is more than
    max_ad_days ago — a flat nobody takes for years is let already or bait
    (2026-12-24, Immobiliare 84509812: online since December 2020, the best
    "real home" for sale, and the agency never answered the user). None when
    newer or when no copy states a date."""
    since = l.get("ad_since") or l.get("published_date")
    if not since:
        return None
    c = criteria() if c is None else c
    if not c.get("max_ad_days"):
        return None
    try:
        days = (date.today() - date.fromisoformat(str(since)[:10])).days
    except ValueError:
        return None
    return str(since)[:10] if days > c["max_ad_days"] else None


def fits_criteria(l: dict, c: dict | None = None) -> bool:
    """A live flat the user would live in (focus_areas.json "criteria"): a
    focus area, the size, the floor (unknown passes, a raised ground floor is
    no first floor), the budget — all-in rent for a rental, price for a
    sale — and not an ad online for years (old_ad)."""
    c = criteria() if c is None else c
    if not c or l.get("is_stale") or l.get("excluded") or l.get("_excluded") or not in_focus(l):
        return False
    if (l.get("sqm") or 0) < (c.get("min_sqm") or 0) or old_ad(l, c):
        return False
    if l.get("floor_n") is not None and l["floor_n"] < (c.get("min_floor") or -99):
        return False
    if (c.get("min_floor") or 0) >= 1 and raised_ground(l):
        return False
    if l.get("rent_mo"):
        cost = l.get("effective_rent_mo") or l["rent_mo"]
        return not c.get("max_rent") or cost <= c["max_rent"]
    return bool(l.get("price")) and (not c.get("max_price") or l["price"] <= c["max_price"])


# Scan areas that hold the focus areas, per site — the zone slots sweep them
# first each time the window opens (2026-10-30, the user: "always prioritise
# Corso Genova, Porta Romana, Crocetta, Guastalla, Missori and Solari").
# Read off the listings: a site's area is a priority when enough of its
# live listings are in focus. Cached by the rentals file's mtime.
_PRIORITY_CACHE: dict = {}


def priority_slugs(source: str, min_n: int = 15, min_share: float = 0.10,
                   only_a: bool = False) -> set:
    """{scan_area} of `source` with ≥ min_n live listings in a focus area
    (zone A only with only_a) making up ≥ min_share of the area's live
    listings."""
    rentals = data_dir.listings_path("milano", "rental")
    try:
        mtime = rentals.stat().st_mtime
    except OSError:
        return set()
    key = (mtime, PATH.stat().st_mtime if PATH.exists() else 0)
    if _PRIORITY_CACHE.get("key") != key:
        try:
            rows = json.loads(rentals.read_text())
        except (OSError, ValueError):
            rows = []
        counts: dict = {}
        for l in rows:
            if l.get("is_stale") or not l.get("scan_area"):
                continue
            c = counts.setdefault((l.get("source") or "immobiliare", l["scan_area"]), [0, 0, 0])
            t = tier(l)
            c[0] += 1
            c[1] += t is not None
            c[2] += t == "A"
        _PRIORITY_CACHE.clear()
        _PRIORITY_CACHE.update(key=key, counts=counts)
    k = 2 if only_a else 1
    return {area for (src, area), c in _PRIORITY_CACHE["counts"].items()
            if src == source and c[k] >= min_n and c[k] >= min_share * c[0]}
