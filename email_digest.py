#!/usr/bin/env python3
from __future__ import annotations  # X | Y syntax works on Python 3.9+
"""
email_digest.py
───────────────
Daily digest of new Milano rental listings.
Configuration is stored in email_config.json at project root.

Usage (standalone test):
    python3 email_digest.py
"""

import html as _html
import math
import json
import re as _re
import smtplib
import sys
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import focus_areas as fa

BASE_DIR    = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "email_config.json"

# Public dashboard URL (Cloudflare Pages). Override via the LUME_DASHBOARD_URL
# env var when running against a custom domain or the Pages preview branch.
import os as _os
# Was "https://lume.pages.dev" until 2026-12-13: not this project's site.
DASHBOARD_URL = _os.environ.get("LUME_DASHBOARD_URL", "https://immobiliare-scorer.pages.dev")

DEFAULT_CONFIG: dict = {
    "enabled":   False,
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_user": "",
    "smtp_pass": "",
    "to_addrs":  [],
    "digest_hour": 8,
    "filters": {
        "min_score": 0,
        "max_rent":  0,
        "min_rooms": 0,
        "areas":     [],
    },
}


# ── Config helpers ─────────────────────────────────────────────────────────────

def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            saved  = json.loads(CONFIG_PATH.read_text())
            result = {**DEFAULT_CONFIG, **saved}
            result["filters"] = {**DEFAULT_CONFIG["filters"],
                                  **saved.get("filters", {})}
            return result
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))


# ── Filter helpers ─────────────────────────────────────────────────────────────

def apply_digest_filters(listings: list, filters: dict) -> list:
    """Apply email-specific filters (separate from scanner filters)."""
    result     = listings
    min_score  = int(filters.get("min_score") or 0)
    max_rent   = int(filters.get("max_rent")  or 0)
    min_rooms  = int(filters.get("min_rooms") or 0)
    areas      = [a.lower().strip() for a in (filters.get("areas") or []) if a]

    if min_score:
        result = [l for l in result if (l.get("score_total") or 0) >= min_score]
    if max_rent:
        result = [l for l in result if (l.get("rent_mo") or 0) <= max_rent]
    if min_rooms:
        result = [l for l in result if (l.get("rooms") or 0) >= min_rooms]
    if areas:
        result = [l for l in result
                  if any(a in (l.get("neighbourhood") or "").lower() for a in areas)]
    return result


MAX_TILES = 6   # the best ones; the rest are counted and linked


def fits_you(listings: list) -> list:
    """The new flats the user would live in (2026-12-13): focus_areas
    criteria (their zones street by street, >= 60 m2, 1st floor and up,
    <= EUR 2,200 all-in) plus a separate bedroom (2+ rooms and not a studio
    by its text) and no "casa di ringhiera", leaving out suspect prices,
    room lets, auctions and short lets. The old email_config filters
    (rent <= EUR 1,100, five neighbourhood names, score >= 80) let 2 of the
    107 such flats through between 21/11 and 1/12.
    One per flat across sites; zone A first, then B (focus_areas.tier);
    parquet first within each, then highest Lume score."""
    return _pick(l for l in listings if l.get("rent_mo"))


def sales_for_you(listings: list) -> list:
    """The same for flats for sale (2026-12-24), up to criteria max_price:
    no auctions, bare ownership or offices (excluded by the scoring), nor a
    price the comps call impossible. One sold with a tenant stays, marked."""
    return _pick(l for l in listings if l.get("price") and _is_sale(l))


def _is_sale(l: dict) -> bool:
    return l.get("source") in ("sale", "idealista_sale")


def _pick(listings) -> list:
    c = fa.criteria()
    out = []
    for l in listings:
        if not fa.fits_criteria(l, c):
            continue
        # Not a home to live in for years: a price the comps call impossible,
        # fake or room lets, auctions, short lets / corporate rentals.
        if any(l.get(k) for k in ("price_suspect", "is_fake", "is_room_let", "is_auction", "is_nuda_proprieta")):
            continue
        if _is_sale(l) and l.get("extreme_underpricing"):
            continue
        if "short-let" in str(l.get("score_cap_reason") or ""):
            continue
        if (l.get("rooms") or 0) < 2 or l.get("text_says_studio"):
            continue
        if "ringhiera" in _text(l):
            continue
        out.append(l)
    # One flat listed on several sites (dup_group) shows once: the copy with
    # the best score, naming the other sites.
    best: dict = {}
    for l in out:
        g = l.get("dup_group") or l.get("id")
        if g not in best or (l.get("score_total") or 0) > (best[g].get("score_total") or 0):
            best[g] = l
    sites: dict = {}
    copies: dict = {}
    for l in out:
        g = l.get("dup_group") or l.get("id")
        sites.setdefault(g, []).append(l.get("source"))
        copies.setdefault(g, []).append(str(l["id"]))
    flats = []
    for g, l in best.items():
        l = dict(l)
        l["_also_on"] = sorted({s for s in sites[g] if s and s != l.get("source")})
        l["_copies"] = copies[g]
        l["_tier"], l["_walk"] = fa.tier(l), fa.walk(l)
        flats.append(l)
    # Zone A first (2026-12-13: within a few minutes on foot of Corso Genova,
    # Crocetta, Porta Romana), then B; parquet, score, value within each.
    # Within a zone: real homes first (scoring.casa_vera, 2026-12-13), then
    # "almost" and, for sale, the right spaces to redo; then parquet, score,
    # value.
    cv = lambda l: {"yes": 0, "almost": 1, "redo": 1}.get((l.get("photo_features") or {}).get("casa_vera"), 2)
    value = lambda l: l.get("comps_sale_delta_pct") if _is_sale(l) else l.get("comps_delta_pct")
    flats.sort(key=lambda l: (l["_tier"] != "A", cv(l), "parquet" not in _text(l), -(l.get("score_total") or 0),
                              value(l) if value(l) is not None else 9e9))
    return flats


def _text(l: dict) -> str:
    return " ".join(str(l.get(k) or "") for k in
                    ("description", "photo_note_it", "photo_note_en", "title", "photo_features", "photo_tags")).lower()


def _all_in(l: dict):
    """Monthly rent + condo fees, as the dashboard shows it."""
    return l.get("effective_rent_mo") or l.get("rent_mo")


# ── Design (2026-12-13) ─────────────────────────────────────────────────────────
# One column, max 560 px, email-safe (tables, inline styles, solid hex, no SVG)
# so it survives Gmail iOS and its dark mode. A tile is the dashboard card the
# user approved: photo, all-in price + score ring, money line, "rooms · m² ·
# floor, lift", zone · street, up to two reasons, "Open on <site>". An unknown
# value is a muted word with a dashed circle, never "?". Spec and mockup were
# made by a design review against Rightmove / Zillow / Redfin / Idealista alerts.

_INK, _SEC, _MUTED, _DOT = "#1A1A1A", "#6B6560", "#6F6962", "#A09990"
_GOOD, _WARN, _BAD, _GEM, _BRAND = "#1F6B4C", "#8A5410", "#B42318", "#5B3FB0", "#2A7A5A"
_SITES = {"immobiliare": "Immobiliare.it", "idealista": "Idealista", "casait": "Casa.it", "subito": "Subito.it",
          "sale": "Immobiliare.it", "idealista_sale": "Idealista"}
_SEP = f'<span style="color:{_DOT};font-weight:400;">&nbsp;· </span>'


def _fmt(n) -> str:
    """Thousands-separated integer string."""
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "–"


def _floor_display(l: dict) -> str | None:
    """Short floor label for the plain-text part."""
    fn    = l.get("floor_n")
    floor = (l.get("floor") or "").strip()
    if fn is not None:
        if fa.raised_ground(l): return "Raised ground floor"
        if fn == 0:  return "Ground floor"
        if fn  < 0:  return "Basement"
        return f"Floor {fn}"
    if floor:
        m = _re.search(r'(\d+)', floor)
        if m:   return f"Floor {m.group(1)}"
        if _re.search(r'terra|ground', floor, _re.I):
            return "Ground floor"
        return floor[:14]
    return None


def _e(s) -> str:
    return _html.escape(str(s or ""), quote=True)


def _nb(s) -> str:
    """Keep a short phrase on one line (and iOS from auto-linking a street)."""
    return _e(s).replace(" ", "&nbsp;")


def _unk(word: str) -> str:
    return (f'<span style="color:{_MUTED};font-weight:500;white-space:nowrap;">'
            f'<span style="display:inline-block;width:9px;height:9px;border:1px dashed #8C857E;'
            f'border-radius:50%;margin-right:4px;vertical-align:-1px;"></span>{_e(word)}</span>')


def _tone(text: str, color: str) -> str:
    return f'<span style="color:{color};font-weight:600;white-space:nowrap;">{_e(text)}</span>'


def _money(l: dict) -> tuple:
    """(total, unit, cost part html, cost part text) — the dashboard's
    monthlyCost; for a sale the price, its EUR/m2 and the condo fees."""
    if _is_sale(l):
        bits = [f"€{_fmt(l['price'] / l['sqm'])}/m²"] if l.get("sqm") else []
        if l.get("spese_condominiali"):
            bits.append(f"condo €{_fmt(l['spese_condominiali'])}/mo")
        sep = "&nbsp;· "
        return l["price"], "", sep.join(f'<span style="white-space:nowrap;">{_e(b)}</span>' for b in bits), " · ".join(bits)
    rent  = l.get("rent_mo") or 0
    incl  = l.get("condo_included") is True
    condo = 0 if incl else (l.get("spese_condominiali") or 0)
    if condo > rent * 0.5:          # a yearly figure typed as monthly
        return rent, "/mo rent only", _tone("fees to check", _WARN), "fees to check"
    total = rent + condo
    if incl:
        return total, "/mo all-in", _tone("fees included", _GOOD), "fees included"
    if condo:
        txt = f"rent €{_fmt(rent)} + condo €{_fmt(condo)}"
        html = _tone(txt, _WARN) if condo >= 0.25 * rent else f'<span style="white-space:nowrap;">{_e(txt)}</span>'
        return total, "/mo all-in", html, txt
    return total, "/mo rent only", _unk("condo not stated"), "condo not stated"


def _vs_nearby(l: dict) -> tuple:
    """(html, text) or (None, None) — the comps verdict; OMI is never shown."""
    if l.get("price_suspect"):
        return _tone("Check the price", _WARN), "check the price"
    dp = l.get("comps_sale_delta_pct") if _is_sale(l) else l.get("comps_delta_pct")
    if dp is None:
        return None, None
    n = round(abs(dp))
    if n < 1:
        return f'<span style="white-space:nowrap;">In line with nearby</span>', "in line with nearby"
    txt = f"{n}% {'below' if dp < 0 else 'above'} nearby"
    if dp <= -5:
        return _tone(txt, _GOOD), txt
    if dp >= 5:
        return _tone(txt, _BAD), txt
    return f'<span style="white-space:nowrap;">{txt}</span>', txt


def _facts(l: dict) -> str:
    rooms, sqm, fn = l.get("rooms"), l.get("sqm"), l.get("floor_n")
    parts = [("Studio" if rooms == 1 else f"{rooms} rooms") if rooms else _unk("rooms"),
             f"{_fmt(sqm)} m²" if sqm else _unk("m²")]
    if fn is None:
        floor = _unk("floor")
    elif fn < 0:
        floor = f'<span style="color:{_BAD};">Basement</span>'
    else:
        floor = "Raised ground floor" if fa.raised_ground(l) else "Ground floor" if fn == 0 else f"Floor {fn}"
        lift = l.get("elevator")
        if fn >= 2:
            if lift is True:
                floor += ", lift"
            elif lift is False:
                floor += f', <span style="color:{_BAD if fn >= 4 else _WARN};">no lift</span>'
            else:
                floor += ", " + _unk("lift")
        elif fn == 1 and lift is True:
            floor += ", lift"
    parts.append(floor)
    if (l.get("bathrooms") or 0) >= 2:
        parts.append(f"{l['bathrooms']} baths")
    if (rooms or 0) >= 3 and l.get("bedrooms") is not None:
        parts.append(f"{l['bedrooms']} bedroom{'s' if l['bedrooms'] != 1 else ''}")
    return _SEP.join(p if p.startswith("<span") else f'<span style="white-space:nowrap;">{p}</span>' for p in parts)


def _street(l: dict) -> str:
    parts = [p.strip() for p in (l.get("address") or "").split(",") if p.strip()]
    if not parts:
        return ""
    s = parts[0]
    if len(parts) > 1 and _re.fullmatch(r"\d+\s*[a-zA-Z]?(/\w+)?", parts[1]):
        s += " " + parts[1]
    s = _re.sub(r"\s+", " ", s)
    return s[:1].upper() + s[1:]


def _reasons(l: dict) -> tuple:
    """(positive text, (negative text, sentiment)) — property reasons and the
    short-let flag only: price reasons repeat the money line, location ones
    the metro (or a no-geo artefact)."""
    pos = neg = None
    seen = set()
    for r in l.get("score_reasons") or []:
        if not isinstance(r, dict):
            continue
        key = r.get("i18n_key") or r.get("text")
        if key in seen:
            continue
        seen.add(key)
        if key == "reason.price.corporate":
            txt, s = "Short-let / corporate agency", "warn"
        elif (r.get("component") or "").lower() != "property" or key == "reason.property.no_lift":
            continue
        else:
            txt = _re.sub(r"(?i)^below average for the area\s*—\s*", "", r.get("text") or "")
            txt = _re.sub(r"(?i)(^|,\s*)floor \d+ with lift", "", txt).strip(" ,")
            s = r.get("sentiment")
        if not txt:
            continue
        txt = txt[0].upper() + txt[1:]
        if s == "positive" and pos is None:
            pos = txt
        elif s in ("negative", "warn") and neg is None:
            neg = (txt, s)
    return pos, neg


def _sale_warnings(l: dict) -> list:
    """What to know before calling about a flat for sale (scoring.sale_traps
    and its stated condition)."""
    if not _is_sale(l):
        return []
    from comps_engine import condition_group
    flags = l.get("text_flags") or []
    return [w for on, w in (
        ("tenanted" in flags, "Sold with a tenant in it"),
        ("use_change" in flags, "Registered as an office: needs a change of use"),
        (condition_group(l) == "needs_work", "To renovate"),
    ) if on]


def _img(l: dict) -> str:
    u = l.get("thumbnail") or ""
    if "im-cdn.it/image/" in u:
        u = _re.sub(r"/[a-z]+-c\.jpg$", "/xs-c.jpg", u)     # 640 px, as the dashboard does
    elif "idealista." in u:
        u = _re.sub(r"\.webp$", ".jpg", u)
    elif "casa.it/" in u:
        u = u.replace("/360x265/", "/1024x768/")
    return u if u.startswith("https://") else ""


def _ring(score) -> str:
    if score is None:
        return ""
    s = int(score)
    ring, ink = (("#2A7A5A", _GOOD) if s >= 70 else ("#E8922A", _WARN) if s >= 45 else ("#E05C4B", _BAD))
    return (f'<div style="width:40px;height:40px;border:3px solid {ring};border-radius:23px;font-size:16px;'
            f'line-height:40px;font-weight:700;color:{ink};text-align:center;">{s}</div>'
            f'<div style="font-size:11px;line-height:14px;color:{_MUTED};text-align:center;padding-top:3px;">score</div>')


def _listing_tile(l: dict) -> str:
    url   = _e(l.get("url") or DASHBOARD_URL)
    zone  = l.get("neighbourhood") or ""
    street = _street(l)
    img   = _img(l)
    total, unit, cost_html, _ = _money(l)
    vs_html, _ = _vs_nearby(l)

    photo = ""
    if img:
        photo = (f'<tr><td bgcolor="#F2EFE9" style="padding:0;background-color:#F2EFE9;border-radius:13px 13px 0 0;">'
                 f'<a href="{url}" target="_blank" style="display:block;text-decoration:none;">'
                 f'<img src="{_e(img)}" width="558" alt="Photo: {_e(", ".join(x for x in (zone, street) if x))}" '
                 f'style="display:block;width:100%;max-width:100%;height:auto;border:0;border-radius:13px 13px 0 0;'
                 f'font-size:14px;line-height:20px;color:{_SEC};"></a></td></tr>')

    kick = []
    cv = (l.get("photo_features") or {}).get("casa_vera")           # the user's "casa vera"
    if cv == "yes":
        kick.append(("Real home", _GOOD))
    elif cv == "redo":                 # for sale only: right spaces, to be redone
        kick.append(("Right spaces, needs work", _WARN))
    if "parquet" in _text(l):          # one of the user's must-haves; the sort puts these first
        kick.append(("Parquet", _GOOD))
    if l.get("hidden_gem"):
        kick.append(("Hidden gem", _GEM))
    elif l.get("good_value"):
        kick.append(("Great value", _GOOD))
    was, now = l.get("relisted_from_rent") or 0, l.get("rent_mo") or 0
    if was > now > 0 and round((was - now) / was * 100) >= 1:
        kick.append((f"Price cut −{round((was - now) / was * 100)}%", _GOOD))
    if len(kick) < 2 and (l.get("agency_type") == "user" or l.get("source") == "subito"):
        kick.append(("Private seller" if _is_sale(l) else "Private landlord", _GOOD))
    kicker = ""
    if kick:
        kicker = (f'<div style="font-size:12px;line-height:16px;font-weight:700;letter-spacing:0.6px;'
                  f'text-transform:uppercase;padding-bottom:6px;">'
                  + f'<span style="color:{_DOT};">&nbsp;· </span>'.join(f'<span style="color:{c};">{_e(t)}</span>' for t, c in kick[:2])
                  + '</div>')

    money_line = cost_html + (f"&nbsp;· {vs_html}" if vs_html else "")
    if street and street.lower() != zone.lower():
        place = (f'<span style="color:{_INK};font-weight:600;">{_e(zone)}</span>&nbsp;· {_nb(street)}' if zone
                 else f'<span style="color:{_INK};font-weight:600;">{_nb(street)}</span>')
    else:
        place = f'<span style="color:{_INK};font-weight:600;">{_e(zone)}</span>'
    walk = ""
    if l.get("_walk") and l.get("_tier"):
        a = l["_tier"] == "A"
        walk = (f'<div style="font-size:14px;line-height:20px;color:{_SEC};padding-top:2px;">'
                f'<span style="color:{_GOOD if a else _INK};font-weight:600;">Zone {l["_tier"]}</span>'
                + (f'&nbsp;· {_e(_walk_text(l))}' if _walk_text(l) else '') + '</div>')
    metro = ""
    # The metro stop, unless it is the heart just named (Crocetta).
    if (l.get("metro_nearest_name") and l.get("metro_walk_min")
            and not (l.get("_walk") and l["_walk"][1].lower() == str(l["metro_nearest_name"]).lower())):
        metro = (f'<div style="font-size:14px;line-height:20px;color:{_SEC};padding-top:2px;">'
                 f'{int(l["metro_walk_min"])} min walk to {_e(l["metro_nearest_name"])}</div>')
    pos, neg = _reasons(l)
    reasons = ""
    if pos:
        reasons += (f'<div style="font-size:14px;line-height:20px;color:{_GOOD};padding-top:8px;">'
                    f'<span style="font-weight:700;">✓</span>&nbsp; {_e(pos)}</div>')
    if neg:
        c = _WARN if neg[1] == "warn" else _BAD
        reasons += (f'<div style="font-size:14px;line-height:20px;color:{c};padding-top:{2 if pos else 8}px;">'
                    f'<span style="font-weight:700;">✕</span>&nbsp; {_e(neg[0])}</div>')
    for k, w in enumerate(_sale_warnings(l)):
        reasons += (f'<div style="font-size:14px;line-height:20px;color:{_WARN};padding-top:{2 if reasons or k else 8}px;">'
                    f'<span style="font-weight:700;">!</span>&nbsp; {_e(w)}</div>')
    note = ""
    if l.get("photo_note_en"):
        note = (f'<div style="font-size:14px;line-height:20px;color:{_SEC};padding-top:6px;">'
                f'Photos: {_e(l["photo_note_en"])}</div>')

    site = _SITES.get(l.get("source") or "", "the site")
    also = [s for s in l.get("_also_on") or [] if s != l.get("source")]
    also_cell = (f'<td align="right" style="font-size:13px;line-height:20px;color:{_MUTED};">'
                 f'also on {_e(", ".join(_SITES.get(s, s) for s in also))}</td>') if also else ""

    return f'''<tr><td style="padding:0 0 16px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#FFFFFF" style="background-color:#FFFFFF;border:1px solid #E8E4DE;border-radius:14px;border-collapse:separate;overflow:hidden;">
  {photo}
  <tr><td style="padding:14px 16px 2px;">
    {kicker}
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
      <td valign="top" style="padding-right:12px;">
        <a href="{url}" target="_blank" style="text-decoration:none;color:{_INK};"><span style="font-size:26px;line-height:32px;font-weight:700;color:{_INK};letter-spacing:-0.4px;">€{_fmt(total)}</span><span style="font-size:14px;line-height:32px;font-weight:500;color:{_SEC};">&nbsp;{unit}</span></a>
        <div style="font-size:14px;line-height:20px;color:{_SEC};padding-top:1px;">{money_line}</div>
      </td>
      <td width="46" valign="top" align="center" style="width:46px;">{_ring(l.get("score_total"))}</td>
    </tr></table>
    <div style="font-size:16px;line-height:22px;font-weight:600;color:{_INK};padding-top:10px;">{_facts(l)}</div>
    <div style="font-size:15px;line-height:21px;color:{_SEC};padding-top:3px;">{place}</div>
    {walk}{metro}{reasons}{note}
  </td></tr>
  <tr><td style="padding:10px 16px 0;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-top:1px solid #EFEBE5;"><tr>
      <td><a href="{url}" target="_blank" style="display:block;padding:13px 0;font-size:15px;line-height:20px;font-weight:600;color:{_GOOD};text-decoration:none;">Open on {_e(site)}&nbsp;→</a></td>
      {also_cell}
    </tr></table>
  </td></tr>
</table>
</td></tr>'''


def _walk_text(l: dict) -> str:
    """"5 min from Crocetta" — rounded up like the dashboard (cards.js
    _zoneMarkHtml), so zone A always reads ≤ walk_min and B above it;
    "about" when the ad has no house number; "" when the position is only
    the zone's or a metro stop's."""
    kind = fa.place_kind(l)
    if kind in ("zone", "metro"):
        return ""
    m, heart = l["_walk"]
    return f"{'about ' if kind == 'about' else ''}{max(1, math.ceil(m))} min from {heart}"


def _hearts_line() -> str:
    """"Conca del Naviglio, Crocetta or Via Crema" and the minutes, from
    focus_areas.json "core"."""
    try:
        c = fa.core()
    except Exception:
        c = {}
    names = [h.get("name") for h in c.get("hearts") or [] if h.get("name")]
    if not names:
        return "", 0
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return joined, int(c.get("walk_min") or 0)


def _counts(listings: list) -> "tuple[int, int] | None":
    """(zone A, zone B) or None when the rows carry no tier (no criteria)."""
    if not listings or "_tier" not in listings[0]:
        return None
    a = sum(1 for l in listings if l.get("_tier") == "A")
    return a, len(listings) - a


def _title(n: int, ab: "tuple[int, int] | None", sale: bool = False) -> str:
    flat = lambda k: f"new flat{'s' if k != 1 else ''}" + (" for sale" if sale else "")
    if ab is None:
        return f"{n} {flat(n)} that fit{'s' if n == 1 else ''} you"
    a, b = ab
    if a:
        return f"{a} {flat(a)} in zone A" + (f" (+{b} in B)" if b else "")
    return f"{b} {flat(b)} in zone B"


# Flats the email's button names in its link (a few KB of URL at most).
LINK_MAX_FLATS = 60


def _lume_link(flats: list, sale: bool = False) -> str:
    """The dashboard showing exactly the email's flats (2026-12-15, the user:
    the button opened the dashboard unfiltered). A ?c= link in the format
    of a shared collection (collections.js decodeFromUrl), marked as the
    email's ("e"), so the dashboard sets its own filters aside. "i" names
    every copy of each flat and its duplicate group (scoring's dup_group, an
    id too): the dashboard shows the copy it prefers, maybe one first seen
    before today and so not among these. "f" is how many flats, for the
    "no longer online" count; "k":"s" opens For sale."""
    import base64
    flats = flats[:LINK_MAX_FLATS]
    ids = list(dict.fromkeys(i for l in flats
                             for i in [*(l.get("_copies") or [str(l["id"])]), l.get("dup_group")] if i))
    d = datetime.now()
    payload = json.dumps({"n": f"{d.day}/{d.month}", "i": ids, "f": len(flats), "e": 1, **({"k": "s"} if sale else {})},
                         separators=(",", ":"))
    enc = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"{DASHBOARD_URL.rstrip('/')}/?c={enc}"


def _date_label() -> str:
    d = datetime.now()
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def _preheader(listings: list, total: int) -> str:
    l = listings[0]
    t, unit, _, _ = _money(l)
    bits = [l.get("neighbourhood"), f"€{_fmt(t)} {unit.removeprefix('/mo ')}".strip(),
            f"{l['rooms']} rooms" if l.get("rooms") else None,
            f"{_fmt(l['sqm'])} m²" if l.get("sqm") else None,
            (_floor_display(l) or "").lower() or None]
    s = "Top today: " + ", ".join(b for b in bits if b)
    if total > 1:
        s += f" — and {total - 1} more"
    return _e(s) + "&#847;&zwnj;&nbsp;" * 12


def _tiles(listings: list, ab: "tuple[int, int] | None") -> str:
    hearts, walk_min = _hearts_line()
    tiles = []
    for k, l in enumerate(listings):
        # Zone B starts: its own heading, after the zone A flats.
        if ab and ab[0] and l.get("_tier") != "A" and (k == 0 or listings[k - 1].get("_tier") == "A"):
            tiles.append(f'<tr><td style="padding:10px 4px 12px;">'
                         f'<div style="font-size:18px;line-height:24px;font-weight:700;color:{_INK};">Zone B · a bit further</div>'
                         f'<div style="font-size:14px;line-height:20px;color:{_SEC};padding-top:2px;">'
                         f'{ab[1]} in your other zones, more than {walk_min} min on foot from {_e(hearts)}.</div>'
                         f'</td></tr>')
        tiles.append(_listing_tile(l))
    return "\n".join(tiles)


def _button(label: str, link: str | None) -> str:
    return f'''<tr><td style="padding:4px 0 0;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{_BRAND}" style="background-color:{_BRAND};border-radius:12px;border-collapse:separate;"><tr>
    <td align="center"><a href="{_e(link or DASHBOARD_URL)}" target="_blank" style="display:block;padding:15px 16px;font-size:16px;line-height:20px;font-weight:700;color:#FFFFFF;text-decoration:none;text-align:center;">{label}</a></td>
  </tr></table>
</td></tr>'''


def _sale_section(sales: dict) -> str:
    """"For sale", under the rentals (2026-12-24): {"flats", "n", "ab",
    "link"}. In a mail with no rentals it is the whole mail, under its title."""
    flats, n, ab = sales["flats"], sales["n"], sales["ab"]
    rest = n - len(flats)
    zones = [(k, z) for k, z in zip(ab or (), "AB") if k]
    where = (": " + " and ".join(f"{k} in zone {z}" for k, z in zones) if len(zones) > 1
             else f", {'all ' if n > 1 else ''}in zone {zones[0][1]}" if zones else " in your zones")
    return (f'<tr><td style="padding:34px 4px 14px;">'
            f'<div style="font-size:22px;line-height:28px;font-weight:700;color:{_INK};letter-spacing:-0.3px;">For sale</div>'
            f'<div style="font-size:15px;line-height:22px;color:{_SEC};padding-top:2px;">{n} new{where}.</div>'
            f'<div style="font-size:13px;line-height:19px;color:{_MUTED};padding-top:2px;">{_criteria_line(sale=True)}</div>'
            f'</td></tr>\n' + _tiles(flats, ab) + "\n"
            + _button(f"and {rest} more for sale&nbsp;→" if rest > 0 else "Open them in Lume&nbsp;→", sales["link"]))


def _build_html(listings: list, total: int | None = None, ab: "tuple[int, int] | None" = None,
                link: str | None = None, sales: dict | None = None) -> str:
    only_sales = not listings and bool(sales)
    if only_sales:
        listings, total, ab, link = sales["flats"], sales["n"], sales["ab"], sales["link"]
    total = total or len(listings)
    rest  = total - len(listings)
    title = _title(total, ab, only_sales)
    order = "Parquet first, then highest Lume score."
    hearts, walk_min = _hearts_line()
    if ab and hearts and ab[0]:
        sub = f"Within {walk_min} min on foot of {_e(hearts)}. {order}"
    elif ab and hearts:
        sub = (f"None in zone A today. These are in your other zones, more than {walk_min} min "
               f"on foot from {_e(hearts)}. {order}")
    else:
        sub = "The best 6: parquet first, then highest Lume score." if rest > 0 else order
    more  = f"and {rest} more in Lume&nbsp;→" if rest > 0 else "Open Lume&nbsp;→"
    body  = _tiles(listings, ab) + "\n" + _button(more, link)
    if sales and not only_sales:
        body += "\n" + _sale_section(sales)
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<meta name="format-detection" content="telephone=no,address=no,email=no,date=no,url=no">
<title>{_e(title)}</title>
</head>
<body style="margin:0;padding:0;background-color:#F7F5F2;" bgcolor="#F7F5F2">
<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;font-size:1px;line-height:1px;color:#F7F5F2;">{_preheader(listings, total)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#F7F5F2" style="background-color:#F7F5F2;">
<tr><td align="center" style="padding:16px 12px 32px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:560px;">
<tr><td style="padding:4px 4px 18px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td style="font-size:18px;line-height:24px;font-weight:700;color:{_BRAND};letter-spacing:-0.3px;"><span style="display:inline-block;width:12px;height:12px;border-radius:6px;background-color:#E8A23A;vertical-align:middle;margin:-3px 7px 0 0;"></span>lume</td>
    <td align="right" style="font-size:13px;line-height:24px;color:{_MUTED};">{_date_label()}</td>
  </tr></table>
</td></tr>
<tr><td style="padding:0 4px 6px;"><h1 style="margin:0;font-size:26px;line-height:32px;font-weight:700;color:{_INK};letter-spacing:-0.4px;">{_e(title)}</h1></td></tr>
<tr><td style="padding:0 4px 4px;font-size:15px;line-height:22px;color:{_SEC};">{sub}</td></tr>
<tr><td style="padding:0 4px 18px;font-size:13px;line-height:19px;color:{_MUTED};">{_criteria_line(only_sales)}</td></tr>
{body}
<tr><td align="center" style="padding:24px 8px 0;font-size:13px;line-height:20px;color:{_MUTED};">
  New flats from Immobiliare.it, Idealista, Casa.it and Subito.it, every morning.<br>
  Lume&nbsp;· <a href="{_e(DASHBOARD_URL)}" target="_blank" style="color:{_GOOD};text-decoration:underline;">{_e(DASHBOARD_URL.split("://")[-1])}</a>
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>'''


def _criteria_line(sale: bool = False) -> str:
    """The saved-search recap: the criteria the flats were picked by."""
    try:
        import focus_areas as fa
        c = fa.criteria()
    except Exception:
        c = {}
    bits = ["Your zones"]
    if c.get("min_sqm"):
        bits.append(f"{c['min_sqm']} m²+")
    if c.get("min_floor"):
        bits.append(f"{'1st' if c['min_floor'] == 1 else str(c['min_floor']) + 'th'} floor+")
    if sale and c.get("max_price"):
        bits.append(f"up to €{_fmt(c['max_price'])}")
    elif not sale and c.get("max_rent"):
        bits.append(f"up to €{_fmt(c['max_rent'])} all-in")
    bits.append("no studios")
    return "&nbsp;· ".join(_nb(b) for b in bits)


def _build_text(listings: list, total: int | None = None, ab: "tuple[int, int] | None" = None,
                link: str | None = None, sales: dict | None = None) -> str:
    parts = [_text_part(listings, total or len(listings), ab, link)] if listings else []
    if sales:
        parts.append(_text_part(sales["flats"], sales["n"], sales["ab"], sales["link"], sale=True))
    return "\n\n".join(parts)


def _text_part(listings: list, total: int, ab, link: str | None, sale: bool = False) -> str:
    lines = [f"{_title(total, ab, sale)} · {_date_label()}", ""]
    hearts, walk_min = _hearts_line()
    for k, l in enumerate(listings, 1):
        if ab and ab[0] and l.get("_tier") != "A" and (k == 1 or listings[k - 2].get("_tier") == "A"):
            lines += [f"ZONE B · a bit further: {ab[1]} in your other zones, more than {walk_min} min on foot "
                      f"from {hearts}.", ""]
        t, unit, _, cost = _money(l)
        _, vs = _vs_nearby(l)
        head = f"€{_fmt(t)}{unit} ({cost})" + (f" · {vs}" if vs else "")
        if l.get("score_total") is not None:
            head += f" · score {l['score_total']}"
        facts = [f"{l['rooms']} rooms" if l.get("rooms") else "rooms not stated",
                 f"{_fmt(l['sqm'])} m²" if l.get("sqm") else "m² not stated",
                 _floor_display(l) or "floor not stated"]
        street = _street(l)
        lines += [f"{k}. {head}",
                  f"   {' · '.join(facts)}",
                  f"   {' · '.join(x for x in (l.get('neighbourhood'), street) if x)}"]
        if l.get("_walk") and l.get("_tier"):
            lines.append(f"   Zone {l['_tier']}" + (f" · {_walk_text(l)}" if _walk_text(l) else ""))
        lines += [f"   ! {w}" for w in _sale_warnings(l)]
        lines += [f"   {l.get('url', '')}", ""]
    rest = total - len(listings)
    lines.append(f"and {rest} more in Lume: {link or DASHBOARD_URL}" if rest > 0 else f"Open Lume: {link or DASHBOARD_URL}")
    return "\n".join(lines)


# ── Send ───────────────────────────────────────────────────────────────────────

def send_digest(listings: list, config: dict | None = None, sales: list | None = None):
    """
    Send the daily digest for `listings` (rentals) and `sales`, which come
    under them; either may be empty.
    - Loads config from email_config.json if not supplied.
    - Applies digest-specific filters (may differ from scanner filters).
    - If SMTP is not configured, prints to stdout.
    """
    if not listings and not sales:
        return

    if config is None:
        config = load_config()

    # The user's criteria (focus_areas.json); the email_config filters only
    # when there are none.
    import focus_areas as _fa
    matches = fits_you(listings) if _fa.criteria() else apply_digest_filters(listings, config.get("filters", {}))
    to_buy = sales_for_you(sales or []) if _fa.criteria() else []
    if not matches and not to_buy:
        print("  (digest: no new flat fits the criteria — nothing sent)")
        return

    n        = len(matches)
    ab       = _counts(matches)          # (zone A, zone B); fits_you puts A first
    filtered = matches[:MAX_TILES]
    link     = _lume_link(matches)
    sale_part = {"flats": to_buy[:MAX_TILES], "n": len(to_buy), "ab": _counts(to_buy),
                 "link": _lume_link(to_buy, sale=True)} if to_buy else None
    subject  = _title(n, ab) if matches else _title(len(to_buy), _counts(to_buy), sale=True)
    if matches and to_buy:
        subject += f", {len(to_buy)} for sale"
    subject += f" · {_date_label()}"

    smtp_user = (config.get("smtp_user") or "").strip()
    to_addrs  = [a for a in (config.get("to_addrs") or []) if a]
    enabled   = config.get("enabled", False)

    if not enabled or not smtp_user or not to_addrs:
        # Not configured → stdout fallback
        print("\n" + "═" * 62)
        print(f"  DIGEST  {subject}")
        print("═" * 62)
        print(_build_text(filtered, n, ab, link, sale_part))
        print("═" * 62 + "\n")
        return

    msg            = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = smtp_user
    msg["To"]      = ", ".join(to_addrs)
    msg.attach(MIMEText(_build_text(filtered, n, ab, link, sale_part), "plain",  "utf-8"))
    msg.attach(MIMEText(_build_html(filtered, n, ab, link, sale_part), "html",   "utf-8"))

    try:
        with smtplib.SMTP(
            config.get("smtp_host", "smtp.gmail.com"),
            int(config.get("smtp_port", 587)),
        ) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.login(smtp_user, config.get("smtp_pass", ""))
            smtp.sendmail(smtp_user, to_addrs, msg.as_string())
        print(f"  ✓ Digest sent → {', '.join(to_addrs)}  ({n} to rent, {len(to_buy)} for sale)")
    except Exception as exc:
        print(f"  ✗ Email failed: {exc}", file=sys.stderr)


# ── CLI self-test ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    cfg = load_config()
    print(f"Email config: enabled={cfg['enabled']}  user={cfg['smtp_user'] or '(not set)'}")
    print(f"To: {cfg['to_addrs'] or '(not set)'}")
    print(f"Filters: {cfg['filters']}")
    print("Pass a rentals list to send_digest() to test sending.")
