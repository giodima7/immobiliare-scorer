#!/usr/bin/env python3
"""
scoring.py
──────────
Comps-first scoring model for Milano rental listings.
Imported by fetch_rentals.py, fetch_idealista.py, and api.py.

Formula
───────
  score_total = price_vs_comps×W_PRICE + property×W_PROP
                + location×W_LOC + penalty×W_PEN

  Defaults (overridden by scoring_settings.json):
    W_PRICE = 0.40   price vs local comparable listings
    W_PROP  = 0.30   physical / property quality
    W_LOC   = 0.20   location / geo score
    W_PEN   = 0.10   deal-breaker penalty (subtracted)

  penalty_score starts at 100 and counts DOWN; subtracted with W_PEN.

  Missing sub-scores fall back to 50 (neutral) so absent data does not
  penalise a listing.
"""

# ── Professional scoring reference ───────────────────────────────────────────
# property_score() and floor_score() implement the Italian professional
# Coefficienti di Merito standard for property valuation.
#
# Primary sources (all verified May 2026):
#   - FIMAA (Federazione Italiana Mediatori Agenti d'Affari)
#   - Tecnoborsa — Codice delle Valutazioni Immobiliari
#   - OMI Agenzia delle Entrate — quotazioni semestrali + Rapporto Immobiliare 2025
#   - myprojectcasa.it/blog/id/148 — coefficienti di merito tabelle
#   - quifinanza.it — coefficienti merito valore casa
#   - realadvisor.it — coefficienti di valutazione immobili
#
# Update annually or when market conditions shift significantly.
# Current calibration: Milan residential market, May 2026.

from __future__ import annotations
import data_dir
import json
import math
from datetime import date
import re as _re
import sys
from pathlib import Path
from re import compile as re_compile

from comps_engine import (get_comps_benchmark, build_comps_index, assign_condition_hints, condition_group,
                          SHORTLET_PLATFORMS)
from listing_details import apply_details, fill_from_twins, stamp_dup_groups, stamp_relistings
import omi_lookup


# ── Professional Coefficienti di Merito ─────────────────────────────────────
# Source: FIMAA / Tecnoborsa / OMI professional appraisal standard.
# These are percentage adjustments (as decimal fractions) applied to a
# neutral baseline of 50. Each coefficient has a fixed, predictable impact
# regardless of which other fields are populated.

# Floor coefficients: (with_lift_pct, without_lift_pct).
# Baseline (3° piano con ascensore) = 0%.
FLOOR_COEFFICIENTS: dict[str, tuple[float, float]] = {
    'interrato':     (-0.25, -0.25),
    'seminterrato':  (-0.20, -0.20),
    'terra':         (-0.10, -0.10),   # piano terra / rialzato
    'primo':         (-0.05, -0.15),
    'secondo':       (-0.03, -0.15),
    'terzo':         ( 0.00, -0.20),   # neutral with lift
    'quarto_quinto': ( 0.05, -0.25),
    'sesto_nono':    ( 0.10, -0.30),
    'attico':        ( 0.20, -0.20),
}

CONDITION_COEFFICIENTS: dict[str, float] = {
    'nuova_costruzione':  0.10,
    'ottimo':             0.10,
    'ristrutturato':      0.05,
    'buono':              0.00,   # baseline
    'abitabile':          0.00,   # baseline
    'da_ristrutturare':  -0.10,
    'fatiscente':        -0.25,
}

ENERGY_COEFFICIENTS: dict[str, float] = {
    'A4': 0.08, 'A3': 0.08,
    'A2': 0.06, 'A1': 0.06,
    'B':  0.04,
    'C':  0.02,
    'D':  0.00,   # baseline
    'E': -0.02,
    'F': -0.04,
    'G': -0.06,
}

HEATING_COEFFICIENTS: dict[str, float] = {
    'autonomous':            0.05,
    'centralizzato_valvole': 0.02,
    'none':                 -0.03,
    'unknown':               0.00,   # baseline — absence of data is neutral
}


# ── Location Desirability Index (city-relative) ──────────────────────────────
# LDI normalises a zone's purchase price within its CITY's range, not
# Italy's. 80/100 in Naples means "top 20% of Naples", not "top 20% of
# Italy" — otherwise every Roma listing would score artificially low
# against the Milano-calibrated yardstick.

# Per-city caches — populated lazily on first lookup for that city.
_LDI_CACHE: dict[str, dict[str, int]] = {}
_LDI_BOOST_THRESHOLDS: dict[str, float] = {}


def _build_ldi(city: str = "milano") -> dict[str, int]:
    """Normalise OMI compr_mid → 0-100 LDI within a single city's range."""
    try:
        zones = omi_lookup.load_city_zones(city)
    except FileNotFoundError:
        return {}
    values = {
        code: z["compr_mid"]
        for code, z in zones.items()
        if z.get("compr_mid") is not None
    }
    if not values:
        return {}
    lo, hi = min(values.values()), max(values.values())
    if hi == lo:
        return {code: 50 for code in values}
    return {code: round((v - lo) / (hi - lo) * 100) for code, v in values.items()}


def get_ldi(listing: dict) -> int:
    """Return LDI score (0–100) for the listing's city + OMI zone."""
    city = listing.get("city", "milano")
    if city not in _LDI_CACHE:
        _LDI_CACHE[city] = _build_ldi(city)
    return _LDI_CACHE[city].get(listing.get("omi_zona"), 50)


def _get_ldi_boost_threshold(city: str = "milano") -> float:
    """
    City-relative ceiling for the LDI bonus: zones in the TOP 20% of
    that city's price distribution don't get the boost.

    Old Milan-only hardcode was `omi_compr_mid > 5500` — that worked
    for Milan but would either disable the boost everywhere in Roma
    (max compr_mid is similar) or wrongly enable it everywhere in
    Napoli (max compr_mid is lower). The per-city percentile keeps
    the boost firing on city-relative bargains, not Italy-relative.
    """
    if city not in _LDI_BOOST_THRESHOLDS:
        try:
            zones = omi_lookup.load_city_zones(city)
        except FileNotFoundError:
            _LDI_BOOST_THRESHOLDS[city] = float("inf")
            return _LDI_BOOST_THRESHOLDS[city]
        mids = sorted(
            z["compr_mid"] for z in zones.values() if z.get("compr_mid")
        )
        if not mids:
            _LDI_BOOST_THRESHOLDS[city] = float("inf")
        else:
            # Top 20% start at the 80th-percentile index.
            idx = min(int(len(mids) * 0.80), len(mids) - 1)
            _LDI_BOOST_THRESHOLDS[city] = float(mids[idx])
    return _LDI_BOOST_THRESHOLDS[city]


# ── Appreciation rates (per-city, per-fascia) ────────────────────────────────
# Annual nominal appreciation used by the investor view's 5-yr projection.
# Mirrors the Supabase `cities` table (migration 007); keep in sync when
# the DB values change. Last verified: May 2026.
CITY_APPRECIATION_RATES: dict[str, dict[str, float]] = {
    "milano":       {"A": 0.030, "B": 0.025, "C": 0.020, "D": 0.015, "E": 0.010, "R": 0.010},
    "roma":         {"A": 0.025, "B": 0.020, "C": 0.015, "D": 0.010, "E": 0.008, "R": 0.008},
    "napoli":       {"A": 0.020, "B": 0.015, "C": 0.012, "D": 0.010, "E": 0.008, "R": 0.008},
    "la_maddalena": {"A": 0.015, "B": 0.010, "C": 0.008, "D": 0.005, "E": 0.005, "R": 0.005},
}


def get_appreciation_rate(listing: dict) -> float:
    """OMI-sourced annual appreciation rate for this listing's city+fascia."""
    city   = listing.get("city", "milano")
    fascia = (listing.get("omi_fascia") or "C").upper()
    rates  = CITY_APPRECIATION_RATES.get(city, CITY_APPRECIATION_RATES["milano"])
    return rates.get(fascia, rates.get("C", 0.020))


# ── Investment scenario constants ─────────────────────────────────────────────
# Used by the dashboard's 3×3 financing × contract matrix and by the
# investor verdict / card metrics. Python is the authoritative copy —
# the JS in index.html mirrors these numbers and MUST be updated in
# lock-step. The JS engine (computeScenario / computeAllScenarios /
# pickBestScenario) runs client-side so users can tweak assumptions
# in the detail view without a round-trip.
#
# Source: Tecnocasa 2024, OMI Rapporto 2025, Italian tax law
# (cedolare secca, Legge n. 431/1998). Last verified: May 2026.

FINANCING_PROFILES: dict[str, dict] = {
    "cash": {
        "ltv":            0.0,
        "rate":           0.0,
        "term_years":     0,
        "label_en":       "Cash buyer",
        "label_it":       "Acquisto in contanti",
        "description_en": "Full price paid upfront. No mortgage costs but maximum capital lock-up.",
        "description_it": "Prezzo pagato integralmente. Nessun costo mutuo ma massimo capitale impegnato.",
    },
    "mortgage_invest": {
        "ltv":            0.65,
        "rate":           0.043,
        "term_years":     20,
        "label_en":       "Investment mortgage",
        "label_it":       "Mutuo investimento",
        "description_en": "65% LTV, 4.3% rate, 20yr. Standard buy-to-let financing.",
        "description_it": "LTV 65%, tasso 4,3%, 20 anni. Finanziamento standard per investimento.",
    },
    "mortgage_primary": {
        "ltv":            0.80,
        "rate":           0.040,
        "term_years":     25,
        "label_en":       "Primary residence",
        "label_it":       "Prima casa",
        "description_en": "80% LTV, 4.0% rate, 25yr. Requires you live there 18mo+, lower tax, lower yield since you live in it.",
        "description_it": "LTV 80%, tasso 4,0%, 25 anni. Richiede residenza 18+ mesi, tasse ridotte, rendimento ridotto in quanto la abiti.",
    },
}

# mgmt_pct values are realistic agency rates — only applied when the
# dashboard's self-managed toggle is OFF.
#   libero       8 %   full management of a 4-yr lease
#   concordato   5 %   longer lease, less turnover, lighter agency work
#   transitorio 12 %   high turnover, vet-and-sign every 6-18 months
#
# Transitorio also carries four ownership-side costs that libero /
# concordato do not: owner pays utilities (~€150/mo net of tenant
# forfait), furnishing depreciates (~2.5 %/yr of price), property
# insurance is mandatory because the unit is furnished, and the owner
# pays marketing/agency placement between leases. Net effect: ~3-5 pp
# lower returns vs the rent-premium-only model.
CONTRACT_PROFILES: dict[str, dict] = {
    "libero": {
        "rent_factor":          1.00,
        "cedolare_rate":        0.21,
        "imu_discount":         0.00,
        "vacancy_months":       1.0,
        "mgmt_pct":             0.08,
        "utilities_owner_cost": 0,
        "furnishing_amort_pct": 0,
        "insurance_annual":     0,
        "marketing_annual":     0,
        "label_en":       "Canone libero (4+4)",
        "label_it":       "Canone libero (4+4)",
        "description_en": "4-year lease, full market rent, standard 21% cedolare tax.",
        "description_it": "Contratto 4+4 anni, canone di mercato, cedolare secca 21%.",
    },
    "concordato": {
        "rent_factor":          0.80,
        "cedolare_rate":        0.10,
        "imu_discount":         0.25,
        "vacancy_months":       0.5,
        "mgmt_pct":             0.05,
        "utilities_owner_cost": 0,
        "furnishing_amort_pct": 0,
        "insurance_annual":     0,
        "marketing_annual":     0,
        "label_en":       "Canone concordato (3+2)",
        "label_it":       "Canone concordato (3+2)",
        "description_en": "3+2 year lease, ~20% lower rent, 10% cedolare + 25% IMU discount.",
        "description_it": "Contratto 3+2 anni, canone ~20% inferiore, cedolare 10% + IMU -25%.",
    },
    "transitorio": {
        "rent_factor":          1.12,
        "cedolare_rate":        0.10,
        "imu_discount":         0.25,
        "vacancy_months":       2.0,
        "mgmt_pct":             0.12,
        "utilities_owner_cost": 1500,   # owner eats €1.5k/yr net of tenant forfait
        "furnishing_amort_pct": 0.025,  # €8-15k furnishing / 5-7yr ≈ 2.5%/yr of price
        "insurance_annual":     300,
        "marketing_annual":     300,
        "label_en":       "Transitorio (1-18mo)",
        "label_it":       "Transitorio (1-18 mesi)",
        "description_en": "Short-term lease 1-18mo, ~12% higher rent BUT owner pays utilities (~€150/mo net) + furnishing amortisation (~2.5%/yr). Premium often eaten by these costs.",
        "description_it": "Contratto breve 1-18 mesi, canone ~12% superiore MA proprietario paga utenze (~150€/me netti) + ammortamento mobili (~2,5%/anno). Il premio viene spesso eroso da questi costi.",
    },
}

# Cities where canone concordato is signed under an accordo territoriale
# (high-tension housing markets). ANCI list 2024.
CONCORDATO_ELIGIBLE_CITIES: set[str] = {"milano", "roma", "napoli"}

# Zones suitable for transitorio (university districts, business hubs,
# central commuter corridors). Matched as case-insensitive substrings
# against omi_descr OR neighbourhood.
TRANSITORIO_ZONE_KEYWORDS: dict[str, list[str]] = {
    "milano": [
        # Centro & adjacent
        "duomo", "centro", "centro storico", "brera", "cordusio", "cinque vie",
        "turati", "moscova", "porta venezia", "porta romana", "porta vittoria",
        "cadorna", "sant'ambrogio", "sant ambrogio", "guastalla", "tribunale",
        "missori", "crocetta",
        # University districts
        "bocconi", "citta studi", "città studi", "citta' studi",
        "politecnico", "piola", "lambrate",
        # Business / trendy
        "navigli", "porta genova", "isola", "porta nuova", "garibaldi",
        "corso italia", "corso vittorio",
        # Adjacent dense / commuter corridors
        "loreto", "lima",
    ],
    "roma": [
        "centro storico", "trastevere", "monti", "esquilino", "san giovanni",
        "prati", "flaminio", "parioli", "san lorenzo", "pigneto",
        "sapienza", "tor vergata",
    ],
    "napoli": [
        "chiaia", "centro storico", "vomero", "posillipo", "fuorigrotta",
    ],
}

# Purchase-side closing costs as fraction of price.
#   • prima casa (residence): 2% registro + ~2% notary/agency = 4%
#   • seconda casa / pure investment: 9% registro + ~2% other  = 11%
PURCHASE_COSTS: dict[str, float] = {
    "mortgage_primary": 0.04,
    "cash":             0.11,
    "mortgage_invest":  0.11,
}


# ── Legacy module-level LDI (Milan-only) ──────────────────────────────────────
# Kept so unchanged callers (`scoring.LDI["B12"]`, gem/value helpers below)
# keep working. New code should call get_ldi(listing) which resolves the
# right city automatically.
LDI: dict[str, int] = _build_ldi("milano")


# Rental labels: rental_labels() (rent_* settings). The old is_hidden_gem /
# is_good_value helpers were never called — removed with the redesign.


# ── Load scoring settings ────────────────────────────────────────────────────

_SETTINGS_PATH = Path(__file__).parent / "scoring_settings.json"

_DEFAULT_SETTINGS: dict = {
    "w_price":          0.45,   # price is the primary signal
    "w_property":       0.25,   # good property matters less if overpriced
    "w_location":       0.20,
    "w_penalty":        0.10,
    # price_vs_comps thresholds
    "price_great":     -0.15,   # ≤ −15% → score 100
    "price_neutral_lo": -0.03,  # −3% to +5% → score 50 (neutral zone)
    "price_neutral_hi":  0.05,
    "price_bad":         0.20,  # ≥ +20% → score 0
    # Rentals: smooth price score (see price_score_smooth). "legacy" restores
    # the piecewise curve above.
    "price_curve":        "smooth",
    "price_sigma_base":    0.134,   # uncertainty σ = base + spread × (p60−p40)/median
    "price_sigma_spread":  0.56,
    "price_curve_k":       1.4,     # −7 % ≈ 71, −15 % ≈ 88, +20 % ≈ 7 at typical σ
    # Rentals: property score treats unknown features as average (computed
    # per scoring run) instead of "no", and leaves condition to the benchmark.
    "property_impute_unknown": True,
    "property_condition":      False,
    # Idealista search cards only ever say "yes" to balcony / parking /
    # furnished (keyword in the snippet), never "no" — they counted as
    # bonuses with no matching penalties. Treated as unknown until a listing
    # page (listing_details.py) or the same flat on Immobiliare answers.
    "property_ignore_card_flags": True,
    # Rentals: what the price comparison is made on. "asking" = rent alone
    # on both sides (condo fees judged apart, in the property and penalty
    # scores); "known" = rent + fees wherever stated — only ~2 % stated them,
    # so exactly those looked 10–20 % dearer than neighbours with no data;
    # "total" (since 2026-10-18, fees known for ~26 % in Milan, ~70 % of the
    # 75+ / focus-area listings) = what you pay each month: rent + condo +
    # heating billed apart, with the OMI zone's median condo €/m² standing in
    # where a listing states none (internal — never shown). A cheap rent with
    # big fees stops being a deal: of the labelled listings with fees ≥ 25 %
    # of the rent, 26 of 35 lost the label in the measurement; labels overall
    # 402 → 372. The separate fee penalties are off under "total".
    "rent_condo_basis":  "total",
    # Treat the same flat listed at another price as the same flat (comps,
    # twins, "relisted from €X") — price-blind, strict on place.
    "comps_relist_twins": True,
    # Discounts beyond rent_label_delta_floor are more often bad data, fake
    # or already-let listings than deals (the labels already skip them):
    # neutral price score and a "verify" flag instead of a top ranking.
    "rent_price_suspect_neutral": True,
    # photo_eval.py read the photos and they contradict the deal (works
    # needed, basement, not the flat described) with medium/high confidence:
    # no Hidden Gem / Great Value label and the score capped here.
    "photo_contradicts_cap": 69,
    # A photo grade of this or less caps like a "contradicts" (rubric v2).
    "photo_grade_cap_max":   4,
    # The photo grade moves the property score by up to ± this many points
    # (linear from grade 4 to 9; 0 = photos only cap). See apply_photo_verdict.
    "photo_grade_points":    15,       # 2026-10-25, measured: 2,331 scores move (953 ↑, 1,378 ↓), labels unchanged
    # Days on market counted in the penalty score only for rentals.
    "rent_dom_once":         False,
    # Sonnet's photo tags (rubric v5) in the property score: their points,
    # terrace included, clamped to ±photo_tag_max, minus the mean of all
    # tagged readings (so re-read listings aren't favoured over unread ones).
    "photo_tags_score":      True,        # 2026-10-26, measured: 1,044 scores move (±1.8), ≥80 679 → 711, labels unchanged
    "photo_tag_max":         15,
    # A discount counts as much as the photos back it (apply_credible_discount).
    "credible_discount":     True,       # 2026-10-25, measured: top-100 photos 7.1 → 7.4, ≥80 1,084 → 651, labels unchanged
    "credible_unread":       0.7,
    "rent_dom_tiers":        None,
    # A flat under small_brake_max_sqm whose all-in €/m² is more than
    # small_brake_ratio × what a normal-size flat asks in its zone: no label,
    # score capped (apply_small_flat_brake).
    "small_brake_max_sqm": 40,
    "small_brake_ratio":   1.25,
    "small_brake_cap":     69,
    # €-impact adjustment
    "euro_impact_small":  75,   # |monthly diff| < €75 → reduce penalty 30%
    "euro_impact_large": 200,   # |monthly diff| > €200 → full penalty
    # penalty thresholds
    "penalty_dom_stale": 60,    # days-on-market > this → stale penalty
    "penalty_dom_warn":  30,
    # floor + elevator scoring
    "floor_lift_bonus":     28,
    "floor_nolift_penalty": -15,
    # comps engine
    "radii":    [500, 800, 1200],
    "min_comps": 5,
    # Hidden Gem badge thresholds
    # Tightened 2026-05-20 — the old bar let a 45 m² 1-bed 10 min from
    # the nearest metro pass as a "gem" purely on a -18 % comps delta.
    # Hidden Gem now also requires walkable metro + non-cramped layout.
    "gem_total_min":      80,
    "gem_ldi_min":        70,
    "gem_delta_max":      -12.0,
    "gem_property_min":   62,
    "gem_location_min":   62,
    "gem_confidence_min": 60,
    "gem_penalty_min":    75,
    "gem_metro_max_m":    800,     # ≈ 10-min walk; None disables the gate
    "gem_min_sqm_per_room": 22,    # crammed-flat filter
    # Rental labels (redesigned 2026-10-14; sales keep the gem_*/gv_* keys).
    # The discount is judged in units of its own uncertainty (price_z =
    # delta / σ, σ as in price_score_smooth). No area-desirability (LDI) gate
    # — it confined labels to central fascia B (337 of 339) — and no
    # total-score / confidence gates (confidence didn't track accuracy).
    "rent_gv_z_max":             -1.1,   # ≈ −20 % at typical σ
    "rent_gem_z_max":            -1.3,   # ≈ −23 % — and a genuinely good flat:
    "rent_label_delta_floor":    -30.0,  # deeper discounts: verify first, no label
    "rent_label_max_age_days":   60,     # on the market longer → not a bargain
    "rent_gv_min_comps":         15,
    "rent_gem_min_comps":        20,
    "rent_gv_property_min":      45,
    "rent_gv_location_min":      50,
    "rent_gv_penalty_min":       60,
    # 62 = the share of flats 65 used to pass (40 %) before Idealista's
    # yes-only card flags stopped inflating property scores (2026-10-14).
    "rent_gem_property_min":     62,
    "rent_gem_location_min":     80,
    "rent_gem_penalty_min":      75,
    "rent_gem_metro_max_m":      700,
    "rent_gem_min_sqm_per_room": 22,
    # A Subito listing placed at the metro stop its text names
    # (geo_precision "metro", ~330 m off) passes the metro bar by
    # construction: no Hidden Gem for it (Great Value still can).
    "rent_gem_exact_place":      True,
    # Placed by the zone its text names (geo_precision "zone"): no label.
    "rent_label_exact_place":    True,
    # Great Value badge thresholds
    "gv_total_min":       70,
    "gv_ldi_min":         50,
    "gv_delta_max":       -7.0,
    "gv_property_min":    50,
    "gv_location_min":    50,
    "gv_confidence_min":  45,
    "gv_penalty_min":     60,
}


def _load_settings() -> dict:
    try:
        with open(_SETTINGS_PATH) as f:
            overrides = json.load(f)
        return {**_DEFAULT_SETTINGS, **overrides}
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(_DEFAULT_SETTINGS)


# ── Floor parsing ────────────────────────────────────────────────────────────

_FLOOR_MAP: dict[str, int] = {
    # Piano terra / ground
    'T': 0, 'PT': 0, 'TERRA': 0, 'PIANO TERRA': 0,
    'P.T.': 0, 'PT.': 0, 'RDC': 0, 'GROUND': 0, 'G': 0,
    # Piano rialzato / raised ground
    'R': 1, 'RIALZATO': 1, 'PR': 1, 'PIANO RIALZATO': 1,
    # Seminterrato (first below-ground level)
    'S': -1, 'S1': -1, 'SEMI': -1, 'SEMINTERRATO': -1,
    # Interrato / sottosuolo (deeper below ground — cap at -2)
    'I': -2, 'INTERRATO': -2, 'SOTTOSUOLO': -2,
    'S2': -2, 'S3': -2, 'S4': -2, 'S5': -2,
}
_RIALZATO_TOKENS: frozenset[str] = frozenset({'R', 'RIALZATO', 'PR', 'PIANO RIALZATO'})
_RE_FLOOR_NUM = re_compile(r'-?\d+')


def _floor_token(tok: str) -> tuple[int | None, bool]:
    """Parse one floor token. Returns (floor_n, is_rialzato)."""
    t = tok.strip().upper()
    if t in _FLOOR_MAP:
        return _FLOOR_MAP[t], t in _RIALZATO_TOKENS
    m = _RE_FLOOR_NUM.search(t)
    if m:
        return int(m.group()), False
    return None, False


def parse_floor(raw_floor) -> tuple[int | None, str | None]:
    """
    Parse an Immobiliare.it floor field into (floor_n, floor_label).

    Handles:
      - Single codes: T→0, R→1, S→-1, I→-2, digits
      - Sub-basement codes: S2/S3/S4/S5 → -2
      - Compound ranges:  'S, 3' → -1 | '4 - 5' → 4 | 'T, R' → 0
      - Dict with 'abbreviation' key (API floor object)

    Returns (None, None) when unparseable.
    The floor_n for compound strings is the minimum floor (most conservative).
    """
    if raw_floor is None:
        return None, None
    if isinstance(raw_floor, dict):
        raw_floor = raw_floor.get('abbreviation') or raw_floor.get('value') or ''
    s = str(raw_floor).strip()
    if not s or s.upper() in ('NONE', 'N/A', ''):
        return None, None

    # Split compound strings: "S, 3" → ["S","3"], "4 - 5" → ["4","5"]
    import re as _re2
    tokens = _re2.split(r',\s*|\s+[-–]\s+', s)
    tokens = [t.strip() for t in tokens if t.strip()]
    if not tokens:
        return None, None

    parsed: list[int] = []
    has_rialzato = False
    for tok in tokens:
        fn, is_r = _floor_token(tok)
        if fn is not None:
            parsed.append(fn)
        if is_r:
            has_rialzato = True

    if not parsed:
        return None, None

    floor_n = min(parsed)   # most conservative: lowest floor in compound range

    if floor_n <= -2:
        label = 'Interrato'
    elif floor_n == -1:
        label = 'Seminterrato'
    elif floor_n == 0:
        label = 'Piano terra'
    elif floor_n == 1 and has_rialzato:
        label = 'Piano rialzato'
    else:
        label = f'{floor_n}° piano'

    return floor_n, label


# ── Floor scoring ─────────────────────────────────────────────────────────────

def floor_score(listing: dict) -> float:
    """
    Returns the floor coefficient as a decimal percentage adjustment
    (e.g. -0.10 for piano terra, +0.20 for attico with lift).

    Based on Italian professional Coefficienti di Merito standard
    (FIMAA / Tecnoborsa / OMI, 2026). Baseline (3° piano con ascensore) = 0.00.

    Called by property_score() only. penalty_score() now owns its own
    below-ground deal-breaker deductions (those serve a different purpose
    — binary disqualifiers rather than quality gradations).
    """
    floor_n  = listing.get('floor_n')
    elevator = listing.get('elevator')   # True / False / None
    has_lift = elevator is True

    if floor_n is None:
        return 0.00   # unknown floor — neutral, no assumption

    # ── Floor bucket ─────────────────────────────────────────────────────────
    # piano terra (0) and rialzato/1st (1) are treated identically per the
    # professional standard (both -10% regardless of lift).
    if floor_n <= -2:
        bucket = 'interrato'
    elif floor_n == -1:
        bucket = 'seminterrato'
    elif floor_n <= 1:
        bucket = 'terra'
    elif floor_n == 2:
        bucket = 'secondo'
    elif floor_n == 3:
        bucket = 'terzo'
    elif floor_n <= 5:
        bucket = 'quarto_quinto'
    elif floor_n <= 9:
        bucket = 'sesto_nono'
    else:
        # 10° piano and above treated as attico/ultimo piano
        bucket = 'attico'

    coeff_with, coeff_without = FLOOR_COEFFICIENTS[bucket]

    if elevator is None:
        # Lift unknown — blend the two coefficients, biased toward
        # "no lift" for high floors (more conservative).
        if floor_n > 3:
            return coeff_without * 0.6 + coeff_with * 0.4
        return (coeff_with + coeff_without) / 2.0

    return coeff_with if has_lift else coeff_without


# ── Energy class → numeric ───────────────────────────────────────────────────

ENERGY_SCORE = {
    "A4": 10, "A3": 9, "A2": 8, "A1": 7,
    "B":   6, "C":  5, "D":  4, "E":  3, "F": 2, "G": 1,
}


def _energy_numeric(energy_class) -> int | None:
    if not energy_class:
        return None
    return ENERGY_SCORE.get(str(energy_class).strip().upper())


# ── Physical / property score (0–100) ───────────────────────────────────────

def property_parts(listing: dict, settings: dict | None = None) -> dict:
    """
    Score physical quality 0–100 using Italian Coefficienti di Merito.

    Architecture: start from neutral baseline 50, apply percentage
    adjustments for each known attribute. Each coefficient has a fixed
    impact regardless of data coverage — no max_pos normalisation, so a
    +10% condition bonus moves the score by the same amount whether the
    listing has 3 known fields or 13.

    Source: FIMAA / Tecnoborsa / OMI professional appraisal standard.

    Returns {feature: adjustment} for the features this listing states;
    property_score() turns them into the 0–100 score.
    """
    if settings is None:
        settings = {}

    parts: dict = {}   # feature → adjustment, known features only
    cond_key: str | None = None   # captured for the age × condition rule below

    # ── Floor coefficient ────────────────────────────────────────────────────
    if listing.get('floor_n') is not None:
        parts['floor'] = 0.0
        parts['floor'] += floor_score(listing)

    # ── Condition ────────────────────────────────────────────────────────────
    cond_raw = (listing.get('condition') or '').lower().strip()
    if cond_raw:
        parts['condition'] = 0.0
        # Order matters: check 'da_ristrutturare' BEFORE 'ristrutturat' since
        # the substring 'ristruttur' is contained in both.
        if 'fatiscente' in cond_raw:
            cond_key = 'fatiscente'
        elif ('da_ristrutturare' in cond_raw
              or ('da ' in cond_raw and 'ristruttur' in cond_raw)):
            cond_key = 'da_ristrutturare'
        elif 'ottim' in cond_raw:
            cond_key = 'ottimo'
        elif 'nuov' in cond_raw or 'costruz' in cond_raw:
            cond_key = 'nuova_costruzione'
        elif 'ristruttur' in cond_raw:
            cond_key = 'ristrutturato'
        elif 'buon' in cond_raw:
            cond_key = 'buono'
        elif 'abitabil' in cond_raw:
            cond_key = 'abitabile'
        else:
            cond_key = 'buono'   # unknown phrasing → neutral
        parts['condition'] += CONDITION_COEFFICIENTS.get(cond_key, 0.0)

    # ── Building age × condition interaction ─────────────────────────────────
    yr = listing.get('year_built')
    if yr and isinstance(yr, (int, float)) and yr > 1900:
        parts['age'] = 0.0
        age = 2026 - int(yr)
        is_good_cond = cond_key in ('ottimo', 'nuova_costruzione', 'ristrutturato')
        is_poor_cond = cond_key in ('da_ristrutturare', 'fatiscente')
        if   age > 40 and is_good_cond:    parts['age'] += 0.05   # well-maintained historical
        elif 20 < age <= 40 and is_good_cond: parts['age'] += 0.02
        elif age > 40 and is_poor_cond:    parts['age'] -= 0.05   # old AND needs work
        # otherwise no extra age adjustment (condition already captures)

    # ── Exposure / luminosity ────────────────────────────────────────────────
    ext = listing.get('is_external')
    if ext is not None:
        parts['exposure'] = 0.0
        if ext is True:
            parts['exposure'] += 0.05   # external facing (proxy for sud/est/ovest)

    # ── Energy class ─────────────────────────────────────────────────────────
    ec_raw   = (listing.get('energy_class') or '').strip().upper()
    ec_coeff = ENERGY_COEFFICIENTS.get(ec_raw)
    if ec_coeff is not None:
        parts['energy'] = 0.0
        parts['energy'] += ec_coeff

    # ── Balcony / terrazza ────────────────────────────────────────────────────
    balc = listing.get('has_balcony')
    if balc is not None:
        parts['balcony'] = 0.0
        if balc is True:
            parts['balcony'] += 0.04

    # ── Box / garage / posto auto (averaged at +4%) ──────────────────────────
    park = listing.get('has_parking')
    if park is not None:
        parts['parking'] = 0.0
        if park is True:
            parts['parking'] += 0.04

    # ── Heating ──────────────────────────────────────────────────────────────
    ht_raw = (listing.get('heating_type') or '').lower().strip()
    if ht_raw:
        parts['heating'] = 0.0
        if 'autonomous' in ht_raw or 'autonomo' in ht_raw:
            parts['heating'] += HEATING_COEFFICIENTS['autonomous']
        elif 'centraliz' in ht_raw and ('valvol' in ht_raw or 'termost' in ht_raw):
            parts['heating'] += HEATING_COEFFICIENTS['centralizzato_valvole']
        elif 'none' in ht_raw or ht_raw in ('no', 'assente'):
            parts['heating'] += HEATING_COEFFICIENTS['none']
        # other centralised → 0 (baseline)

    # ── Furnished (rental market signal — not a formal coefficient) ──────────
    furn = listing.get('furnished')
    if furn is not None:
        parts['furnished'] = 0.0
        if furn is True:
            parts['furnished'] += 0.08

    # ── Bathrooms (quality signal — not a formal coefficient) ────────────────
    baths = listing.get('bathrooms')
    if baths is not None:
        parts['bathrooms'] = 0.0
        if baths >= 2:
            parts['bathrooms'] += 0.03

    # ── Photo count (listing-quality proxy — penalty only) ───────────────────
    photos = listing.get('photo_count')
    if photos is not None:
        parts['photos'] = 0.0
        if photos < 5:
            parts['photos'] -= 0.05

    # ── Days on market (staleness penalty — not a property coefficient) ──────
    # rent_dom_once: rentals count it in penalty_score only (it was taken
    # off twice, −2.6 and −2.5 on the total past 60 days — 2026-10-25).
    dom = listing.get('days_on_market')
    if dom is not None and not (settings.get("rent_dom_once") and listing.get("rent_mo")):
        parts['dom'] = 0.0
        if   dom > 60:  parts['dom'] -= 0.07
        elif dom > 30:  parts['dom'] -= 0.03

    # ── Condominium fees (cost penalty — not a property coefficient) ─────────
    # Off when the price comparison already uses the total (rent_condo_basis).
    rent_mo = listing.get('rent_mo') or listing.get('price') or 0
    spese   = listing.get('spese_condominiali') or listing.get('condominium_fees') or 0
    if rent_mo and spese and rent_mo > 0 and settings.get("rent_condo_basis") != "total":
        parts['condo'] = 0.0
        if   spese > rent_mo * 0.20:  parts['condo'] -= 0.10
        elif spese > rent_mo * 0.12:  parts['condo'] -= 0.04

    # ── Room efficiency / monolocale size (layout-quality penalty) ───────────
    _sqm   = listing.get('sqm')   or 0
    _rooms = listing.get('rooms') or 0
    if _sqm > 0:
        parts['layout'] = 0.0
        if _rooms >= 2:
            _eff = _sqm / _rooms
            if   _eff < 10:
                parts['layout'] -= 0.20
                listing['_room_efficiency_flag'] = 'severe'
            elif _eff < 16:
                # 16, not 14 (2026-10-24): a 28 m² "bilocale" (14 m²/room)
                # passed clean and scored 77.
                parts['layout'] -= 0.10
                listing['_room_efficiency_flag'] = 'tight'
            else:
                listing['_room_efficiency_flag'] = None
        else:
            # Monolocale / studio — penalise on absolute sqm
            if   _sqm < 30:
                parts['layout'] -= 0.25
                listing['_room_efficiency_flag'] = 'micro_studio'
            elif _sqm < 38:
                parts['layout'] -= 0.15
                listing['_room_efficiency_flag'] = 'small_studio'
            elif _sqm < 45:
                parts['layout'] -= 0.08
                listing['_room_efficiency_flag'] = 'compact_studio'
            else:
                listing['_room_efficiency_flag'] = None
    else:
        listing['_room_efficiency_flag'] = None

    # Rentals: comps are same-condition or condition-adjusted whenever the
    # condition is known, so the benchmark already prices it — adding the
    # coefficient here counted it twice.
    if not settings.get("property_condition", True):
        parts.pop("condition", None)
    if (settings.get("property_ignore_card_flags")
            and listing.get("source") == "idealista"
            and not listing.get("detail_fetched_at")):
        twin = set(listing.get("twin_filled") or ())
        for feat, key in (("balcony", "has_balcony"), ("parking", "has_parking"),
                          ("furnished", "furnished")):
            if key not in twin:
                parts.pop(feat, None)
    return parts


# Scale factor: 1 percentage point of adjustment → PROPERTY_SCALE score points.
# Max positive sweep (attico+lift +20, ottimo +10, balcony +4, box +4,
# external +5, A3 +8, autonomous heat +5, furnished +8, bathrooms +3) ≈ +67%
# Max negative sweep (interrato -25, fatiscente -25, G -6, no-heat -3) ≈ -59%
# 1.5 → +67×1.5 = +100.5 (clamped to 100), -59×1.5 = -88.5 (clamped to 0)
PROPERTY_SCALE = 1.5


def property_score(listing: dict, settings: dict | None = None) -> int:
    """
    0–100 physical quality from property_parts(): neutral baseline 50 plus
    the adjustments, clamped. Returns 50 when no physical fields are known.

    With property_impute_unknown, a feature the listing doesn't state counts
    at its average over the scoring run (settings["_feature_means"], set by
    score_all) instead of "no". Otherwise the score measured how much a
    source reports: Idealista rows (condition, photos, heating never
    stated) scored −11 vs Immobiliare in the same zone and size, and 98 of
    the top 100 were Immobiliare.
    """
    if settings is None:
        settings = {}
    parts = property_parts(listing, settings)
    means = settings.get("_feature_means") if settings.get("property_impute_unknown") else None
    for feat, mean in (means or {}).items():
        parts.setdefault(feat, mean)
    if not parts:
        return 50
    raw = 50.0 + (sum(parts.values()) * 100 * PROPERTY_SCALE)
    return max(0, min(100, round(raw)))


# ── Price-vs-comps score (0–100) ─────────────────────────────────────────────

def price_sigma(comps: dict, settings: dict) -> float:
    """Uncertainty of a rental's discount: wider when its comps disagree."""
    med = comps.get("median") or 0
    spread = ((comps.get("p60") or 0) - (comps.get("p40") or 0)) / med if med > 0 else 0.0
    return settings["price_sigma_base"] + settings["price_sigma_spread"] * max(0.0, spread)


# Benchmarks good enough to hang a label on: nearest flats or the listing's
# own OMI zone — not citywide fascia / OMI-only fallbacks.
_LABEL_BENCHMARKS = {"knn", "knn_stratified", "zone_stratified", "zone_any_condition"}


def rental_labels(listing: dict, price_z: float | None, delta_label_pct: float | None,
                  comps: dict, prop_s: float, loc_s: float, pen_s: float,
                  settings: dict) -> tuple[bool, bool]:
    """
    (good_value, hidden_gem) for a rental — see the rent_* settings.
    Both need a real discount (price_z), a solid benchmark, a listing that
    hasn't sat on the market for months and isn't a short-let platform, and
    a discount no deeper than rent_label_delta_floor (beyond that it's more
    often bait or bad data than a bargain). Hidden Gem additionally needs a
    deeper discount, more comps, better property/location/penalty scores,
    metro within walking distance and an uncramped layout.
    """
    st = settings
    # Placed only by the zone its text names (fetch_subito, ~730 m off):
    # the comparison with nearby flats is too loose for a deal label.
    if st.get("rent_label_exact_place", True) and listing.get("geo_precision") == "zone":
        return False, False
    if (price_z is None or delta_label_pct is None
            or listing.get("_absolute_value_gate_applied") or listing.get("_is_corporate_rental")
            or SHORTLET_PLATFORMS.search(listing.get("agency_name") or "")
            or comps.get("benchmark_source") not in _LABEL_BENCHMARKS
            or delta_label_pct < st["rent_label_delta_floor"]):
        return False, False
    first_seen = listing.get("first_seen_date")
    if first_seen:
        try:
            if (date.today() - date.fromisoformat(first_seen)).days > st["rent_label_max_age_days"]:
                return False, False
        except ValueError:
            pass
    n = comps.get("n_comps") or 0
    good = (price_z <= st["rent_gv_z_max"] and n >= st["rent_gv_min_comps"]
            and prop_s >= st["rent_gv_property_min"] and loc_s >= st["rent_gv_location_min"]
            and pen_s >= st["rent_gv_penalty_min"])
    metro = listing.get("metro_nearest_dist_m")
    sqm, rooms = listing.get("sqm"), listing.get("rooms")
    gem = (good and price_z <= st["rent_gem_z_max"] and n >= st["rent_gem_min_comps"]
           and prop_s >= st["rent_gem_property_min"] and loc_s >= st["rent_gem_location_min"]
           and pen_s >= st["rent_gem_penalty_min"]
           and metro is not None and metro <= st["rent_gem_metro_max_m"]
           and not (st.get("rent_gem_exact_place", True) and listing.get("geo_precision") == "metro")
           and not (sqm and rooms and sqm / rooms < st["rent_gem_min_sqm_per_room"]))
    return good and not gem, gem


def price_score_smooth(delta_pct: float, sigma: float, settings: dict) -> float:
    """
    Rentals: discount in units of its own uncertainty → 0–100, no flat
    regions. The piecewise curve gave 100 to everything ≥15 % below comps
    (−15 % and −37 % tied; 88 of the top 100 at 100) and 0 to everything
    ≥20 % above.

    σ from price_sigma() = base + slope × comps spread ((p60 − p40) /
    median): on Milan long-term rentals the median |ask − benchmark| runs
    10.7 % for the tightest fifth of comp pools to 14.3 % for the widest.
    k sets the steepness so −7 % / −15 % land near their old scores.
    """
    z = delta_pct / sigma
    return 50.0 * math.erfc(settings["price_curve_k"] * z / math.sqrt(2))   # 100·Φ(−k·z)


def price_vs_comps_score(
    delta_pct: float,
    rent_mo: float,
    blended_median: float,
    sqm: float,
    settings: dict,
) -> float:
    """
    Asymmetric piecewise score.

      delta ≤ GREAT  → 100
      GREAT < delta < NEUTRAL_LO → linear 100→50
      NEUTRAL_LO ≤ delta ≤ NEUTRAL_HI → 50
      NEUTRAL_HI < delta < BAD → linear 50→0
      delta ≥ BAD → 0

    Then apply €-impact adjustment:
      if |monthly_diff| < euro_impact_small → soften penalty by 30%
      if |monthly_diff| > euro_impact_large → full penalty (no change)
      between → linear interpolation
    """
    g   = settings["price_great"]
    nlo = settings["price_neutral_lo"]
    nhi = settings["price_neutral_hi"]
    bad = settings["price_bad"]

    if delta_pct <= g:
        raw = 100.0
    elif delta_pct <= nlo:
        raw = 100.0 - (delta_pct - g) / (nlo - g) * 50.0
    elif delta_pct <= nhi:
        raw = 50.0
    elif delta_pct <= bad:
        raw = 50.0 - (delta_pct - nhi) / (bad - nhi) * 50.0
    else:
        raw = 0.0

    # €-impact adjustment (only softens penalty, not bonus)
    if raw < 50.0 and sqm > 0 and blended_median > 0 and rent_mo > 0:
        monthly_diff = abs(rent_mo - blended_median * sqm)
        small = settings["euro_impact_small"]
        large = settings["euro_impact_large"]
        if monthly_diff < small:
            factor = 0.70
        elif monthly_diff > large:
            factor = 1.00
        else:
            factor = 0.70 + 0.30 * (monthly_diff - small) / (large - small)
        deficit = 50.0 - raw
        raw = 50.0 - deficit * factor

    return max(0.0, min(100.0, raw))


# ── Penalty score (starts at 100, counts DOWN) ───────────────────────────────

def penalty_score(listing: dict, settings: dict) -> int:
    """
    Deal-breaker combinations.  Starts at 100 (clean); deductions applied.
    The result is MULTIPLIED by w_penalty in the composite formula, so a
    lower number hurts more.

    NOTE: floor quality is now handled entirely by property_score() via
    FLOOR_COEFFICIENTS. This function only handles floor-based DEAL-BREAKERS
    (interrato/seminterrato hard caps, high-floor-no-lift accessibility)
    that are binary disqualifiers rather than quality gradations.

    Returns int 0–100.
    """
    score   = 100
    sqm     = listing.get("sqm") or 0
    rooms   = listing.get("rooms") or 0
    dom     = listing.get("days_on_market") or 0
    rent_mo = listing.get("rent_mo") or 0
    spese   = listing.get("spese_condominiali") or 0
    floor_n  = listing.get("floor_n")
    elevator = listing.get("elevator")

    # ── Below-ground / ground-floor deal-breaker penalties ──────────────────
    # Separate from the property_score quality coefficient. These represent a
    # deal-breaker signal: most tenants/buyers won't tolerate
    # interrato/seminterrato regardless of price discount.
    if floor_n is not None:
        if floor_n <= -2:
            score -= 55   # interrato — near-disqualifying
        elif floor_n == -1:
            score -= 40   # seminterrato — severe but not total disqualifier
        elif floor_n == 0:
            score -= 20   # ground floor — meaningful drawback

    # ── High-floor-no-lift accessibility deal-breakers ──────────────────────
    # property_score already applied the -20% / -30% quality coefficient.
    # This adds a FURTHER deal-breaker on extreme cases — physical
    # accessibility, not just quality.
    if floor_n is not None and elevator is False:
        if floor_n >= 5:
            score -= 25   # 5th+ floor, confirmed no lift — serious deal-breaker
        elif floor_n >= 4:
            score -= 15   # 4th floor, confirmed no lift — significant

    # ── Size mismatch: very small for rooms declared ────────────────────────
    if sqm > 0 and rooms > 0 and sqm / rooms < 12:
        score -= 15

    # ── Very stale listing ──────────────────────────────────────────────────
    stale = settings.get("penalty_dom_stale", 60)
    warn  = settings.get("penalty_dom_warn",  30)
    # rent_dom_tiers [[days, points], …]: graded by age for rentals — a
    # flat online for 9 months is likelier let than one online for 2.
    tiers = settings.get("rent_dom_tiers") if rent_mo else None
    if tiers:
        score -= next((pts for days, pts in sorted(tiers, reverse=True) if dom > days), 0)
    elif dom > stale:
        score -= 25
    elif dom > warn:
        score -= 10

    # ── Condominium fees eating > 25% of rent ───────────────────────────────
    # (Off under rent_condo_basis "total": the price comparison has them.)
    if rent_mo > 0 and spese > rent_mo * 0.25 and settings.get("rent_condo_basis") != "total":
        score -= 15

    return max(0, score)


# ── Price ceiling ─────────────────────────────────────────────────────────────

def apply_price_ceiling(score_total: float, comps_delta_pct: float) -> int:
    """
    Caps score_total for listings priced above the comps median.
    The more overpriced, the lower the ceiling.
    comps_delta_pct is in percent (e.g. 8.3 for +8.3% above comps).
    """
    if comps_delta_pct <= 0:
        return round(score_total)          # no ceiling for at or below comps
    elif comps_delta_pct <= 5:
        ceiling = 72                       # mildly above — still can be decent
    elif comps_delta_pct <= 10:
        ceiling = 62                       # clearly above — capped at below-average
    elif comps_delta_pct <= 20:
        ceiling = 50                       # significantly above — mediocre at best
    else:
        ceiling = 38                       # very overpriced — poor score regardless
    return min(round(score_total), ceiling)


# Minimum legitimate sale €/m² by city. Anything below this is almost
# certainly an auction (asta giudiziaria), a data error, or a mislabelled
# rental price. Calibrated from the OMI compr_min across each city's
# zones with safety margin so floor sales don't false-positive.
#   milano       — OMI min in D/E fascia is ~1000; 800 = safe margin
#   roma         — OMI min ~750 in periphery; 600 = safe margin
#   napoli       — OMI min ~500 in deep periphery; 400 = safe margin
#   la_maddalena — tourist market, no floor sales below ~€1000/m²
# Default 400 catches anything unmistakably wrong without rejecting
# legitimately cheap stock in cities we haven't tuned yet.
MIN_SALE_PSQM: dict[str, int] = {
    "milano":       800,
    "roma":         600,
    "napoli":       400,
    "la_maddalena": 800,
    "default":      400,
}


def apply_price_floor_gate(listing: dict) -> bool:
    """
    Returns True if `listing` should be excluded for impossibly low
    €/m². Catches three flavours of rubbish:
      • judicial auctions that slipped past the auction-flag detector
      • monthly-rental prices scraped into the sales feed (e.g. €30/m²)
      • plain data errors (price stored as the down payment, etc.)

    Mutates the listing dict in place with diagnostic fields so the
    Settings → Data Quality panel can surface why a row got dropped.
    """
    ask_psqm = listing.get("ask_psqm") or 0
    sqm      = listing.get("sqm")      or 0
    price    = listing.get("price")    or 0
    if not ask_psqm or not sqm or not price:
        return False

    city     = (listing.get("city") or "milano").lower()
    min_psqm = MIN_SALE_PSQM.get(city, MIN_SALE_PSQM["default"])
    if ask_psqm >= min_psqm:
        return False

    listing["_price_floor_gate_applied"] = True
    listing["_price_floor_reason"] = (
        f"€{ask_psqm:.0f}/m² below minimum €{min_psqm}/m² for {city}"
    )
    listing["_excluded"] = True
    return True


# ── Extreme-underpricing suspicion flag ──────────────────────────────────
# A legitimate listing is rarely more than ~40 % below comps. Anything
# beyond that is almost always one of: undetected auction, nuda
# proprietà that slipped the auction filter, mis-categorised square
# metreage, or a misrepresented-address listing comparing against the
# wrong comps. We don't auto-exclude — genuine distressed sales exist
# — but cap the score at 55 and strip gem badges so the row never
# lands at the top of the user's grid. Dashboard surfaces a "verify
# this listing" banner via the _extreme_underpricing flag.
#
# Threshold tightened 2026-05-21: −60 → −40. The previous bar let
# obvious misrepresented-Opera-as-Milan listings (-54.5 % vs comps)
# slip through as "Great Value". −40 % is still wide enough to keep
# real distressed sales in play.
EXTREME_UNDERPRICING_THRESHOLD_PCT: float = -40.0
EXTREME_UNDERPRICING_CAP:           int   = 55


def _apply_exclusion_gates(listing: dict) -> bool:
    """
    Consolidated suspect-listing gate. Returns True if the listing should
    be hidden from the dashboard entirely. Sets _excluded=True + a human-
    readable _excluded_reason and clears any badge that might otherwise
    survive (hidden_gem / good_value / score_total).

    Call at the very top of score_rental() / score_sale_listing() —
    before any comp lookup, before scoring sub-components — so the rest
    of the pipeline doesn't waste cycles on a row the user will never
    see anyway.

    Why a helper: the four suspect flags (is_fake, is_misrepresented_
    address, is_outside_city, is_auction, is_nuda_proprieta) used to
    each have their own ad-hoc early-return inside score_sale_listing/
    score_rental, but is_misrepresented_address + is_outside_city were
    never wired in — so 81 flagged listings sat with the flags set but
    _excluded=False, slipping through every "hide bad listings" filter
    in the dashboard. Single helper = single point of truth.
    """
    # The verdict of an earlier pass is made again here, or lifted: kept on the
    # row, a flat hidden by mistake stayed hidden after the mistake was fixed
    # (2026-12-24). The photos' reason, and those of archived ads, are not
    # made here.
    for k in ("_excluded", "excluded"):
        if not listing.get("is_stale") and listing.get(k + "_reason") != PHOTO_ELSEWHERE_REASON:
            listing.pop(k, None)
            listing.pop(k + "_reason", None)

    exclude_reasons: list[str] = []
    if listing.get("is_fake"):
        exclude_reasons.append("Fake / foreign-property bait listing")
    if listing.get("is_misrepresented_address"):
        exclude_reasons.append(listing.get("misrep_reason")
                               or "Misrepresented address")
    if listing.get("is_outside_city"):
        exclude_reasons.append("Coordinates outside city boundary")
    if listing.get("is_auction"):
        exclude_reasons.append("Auction listing (asta giudiziaria)")
    if listing.get("is_nuda_proprieta"):
        exclude_reasons.append("Nuda proprietà — usufruct retained by seller")
    if listing.get("is_room_let"):
        exclude_reasons.append("A room in a shared flat, not a whole flat")
    if listing.get("is_office"):                  # sales: stamp_sale_traps
        exclude_reasons.append(OFFICE_REASON)

    if not exclude_reasons:
        return False

    listing["_excluded"]        = True
    listing["_excluded_reason"] = "; ".join(exclude_reasons)
    listing["score_total"]      = 0
    listing["hidden_gem"]       = False
    listing["good_value"]       = False
    # Sub-scores zeroed too — keeps the data-quality panel honest
    # (a listing showing score_property=80 next to score_total=0 reads
    # like a bug).
    for sub in ("score_price", "score_property",
                "score_location", "score_penalty"):
        if sub in listing:
            listing[sub] = 0
    return True


def apply_extreme_underpricing_flag(listing: dict, comps_delta_pct: float | None) -> None:
    """
    Mutate `listing` if comps_delta_pct is below the extreme threshold.
    Caps score_total at EXTREME_UNDERPRICING_CAP, clears hidden_gem /
    good_value, sets _extreme_underpricing + _extreme_underpricing_delta
    so the dashboard can render a warning banner.

    Idempotent: re-running on an already-flagged listing is a no-op; a
    listing back above the threshold (or without comps) loses the flag.
    """
    try:
        dp = float(comps_delta_pct)
    except (TypeError, ValueError):
        dp = None
    if dp is None or dp >= EXTREME_UNDERPRICING_THRESHOLD_PCT:
        # Rows come back from the snapshot with the flag under its column
        # name: without this, a listing once −42.5 % kept the "verify"
        # banner (and stayed out of For you) at −37 %, uncapped at 96
        # (Immobiliare 133402426, 2026-10-31; 29 rows that day).
        for k in ("_extreme_underpricing", "_extreme_underpricing_delta",
                  "extreme_underpricing", "extreme_underpricing_delta"):
            listing.pop(k, None)
        return
    listing["_extreme_underpricing"]       = True
    listing["_extreme_underpricing_delta"] = dp
    if (listing.get("score_total") or 0) > EXTREME_UNDERPRICING_CAP:
        listing["score_total"] = EXTREME_UNDERPRICING_CAP
    # Strip gem badges — suspicious listings should never read as gems.
    listing["hidden_gem"] = False
    listing["good_value"] = False


# ── What the description says (text_flags) ───────────────────────────────────
# Words the dashboard filters on but only finds in the description, which a
# grid load leaves out (2026-10-31: parquet, and no case di ringhiera):
# stamped here as text_flags. Measured on 9,045 descriptions that day: 697
# say "parquet" (4 only as "effetto parquet" / "parquet laminato"), 216
# mention "ringhiera" (6 a railing or "non di ringhiera").
_TEXT_PARQUET = _re.compile(r"\bparquet\b", _re.I)
_TEXT_FAKE_PARQUET = _re.compile(r"(?:effetto|finto|simil|tipo|imitazione)[\s-]+parquet|parquet\s+(?:in\s+)?(?:laminato|vinilico|sintetico)", _re.I)
_TEXT_RINGHIERA = _re.compile(r"ringhier\w*|\bballatoi\w*", _re.I)
_TEXT_NOT_RINGHIERA = _re.compile(r"\bno\s+ringhiera|\bnon\s+(?:è\s+|in\s+|di\s+|a\s+)?(?:una\s+)?(?:casa\s+di\s+)?ringhiera"
                                r"|ringhier[ae]\s+(?:in|di)\s+(?:ferro|vetro|metallo|acciaio|legno|ottone|cristallo)", _re.I)


def text_flags(description: str | None) -> list[str]:
    """['parquet', 'ringhiera'] — what the listing's own words say."""
    d = description or ""
    out = []
    if len(_TEXT_PARQUET.findall(d)) > len(_TEXT_FAKE_PARQUET.findall(d)):
        out.append("parquet")
    if any(not _TEXT_NOT_RINGHIERA.search(d[max(0, m.start() - 40):m.end() + 30])
           for m in _TEXT_RINGHIERA.finditer(d)):
        out.append("ringhiera")
    return out


def stamp_text_flags(listing: dict, extra: list | None = None) -> None:
    flags = text_flags(listing.get("description")) + (extra or [])
    # The address shown isn't the site's (stated_address, relocate_zone_only).
    if listing.get("place_from_text") and listing.get("geo_precision") != "metro":
        flags.append("address_from_text")
    if flags:
        listing["text_flags"] = flags
    else:
        listing.pop("text_flags", None)


# ── What a sale's description gives away (2026-12-24) ─────────────────────────
# Sales the card shows as a flat and the text doesn't: sold with a tenant in
# it, registered as an office / shop / workshop, or below street level with
# the floor left blank (id_36950261, "piano S1", scored 91). Read against
# every live sale with a description that day (3,835): 73 tenants, 32 offices
# and 2 basements, each checked by eye. "Da mettere a reddito", "per essere
# locato", a cellar "al piano -1" or a "superficie commerciale" don't count.
_TENANT = _re.compile(
    r"\b(?:attualmente|ad oggi|oggi|già|gia'?|vendut[oa]|vendita|risulta|immobile|appartamento|bilocale|trilocale|è|e'|è stato)\s+"
    r"(?:è\s+|attualmente\s+|già\s+)?(?:locat[oa]|affittat[oa])\b(?!\s+tra\s+i\b)"
    r"|\b(?:locat[oa]|affittat[oa])\s+(?:fino|sino|con\s+(?:regolare\s+)?contratto|a\s+(?:studenti|una?\s))"
    r"|\bcontratto\s+di\s+(?:locazione|affitto)\s+(?:attualmente\s+)?in\s+(?:essere|corso)\b"
    r"|\boccupat[oa]\s+da\s+(?:un\s+)?inquilin|\|\s*locato\s*\|", _re.I)
_NOT_TENANT = _re.compile(r"\b(?:per\s+essere|era|sinora|finora|non)\b[^.!?|]{0,20}$", _re.I)
_YIELD = _re.compile(r"\ba\s+reddito\b", _re.I)
_NOT_YIELD = _re.compile(r"\b(?:mett\w*|mess[oa]|porre|post[oa]|invest\w*|render\w*|essere|pronto|soluzione|opportunit\w*|box)\b"
                         r"[^.!?|]{0,28}$", _re.I)
_OFFICE = _re.compile(
    r"(?:categoria(?:\s+catastale)?|\bcat\.?|accatastat\w+|commerciale)[^.;]{0,45}?\b(?:A\s?/\s?10|C\s?/\s?[123])\b"
    r"|\bufficio\s*[–-]\s*A/10|\baccatastat\w+\s+(?:come\s+|ad?\s+)?(?:uso\s+)?(?:ufficio|laboratorio|negozio)\b"
    r"|\b(?:in\s+vendita|proponiamo)\s+(?:in\s+vendita\s+)?(?:un[oa']?\s+)?(?:\w+\s+){0,2}\**"
    r"(?:laboratorio|(?:immobile|locale|spazio)\s+commerciale)\b"
    r"|\blaboratorio\s+in\s+vendita\b|\b(?:soluzione|unità|immobile|spazio|locale)\s+commerciale\s+(?:di|completamente)\b"
    r"|\bimmobile\s+ad\s+uso\s+ufficio\b", _re.I)
_NOT_OFFICE = _re.compile(r"\b(?:cantin\w*|solai\w*|box|garage|deposit\w*|magazzin\w*|soffitt\w*|superficie|centro|non\s+come|e\s+non)\b"
                          r"[^.]{0,60}$", _re.I)
_USE_CHANGE = _re.compile(r"(?<!senza possibilità di )cambio\s+(?:di\s+)?(?:d['’]\s?uso|destinazione)|convertibil|riconvert", _re.I)
_BELOW = _re.compile(r"\b(?:al|del|un)\s+piano\s+(?:S\s?\d\b|-\s?\d\b|(?:semi[\s-]?)?interrato\b)", _re.I)
_NOT_BELOW = _re.compile(r"\b(?:cantin\w*|solai\w*|box|garage|post[oi]|ripostigli\w*|deposit\w*|tavern\w*|hobby|scala|livell[oi]|interna|scend\w*"
                         r"|lavanderia)\b[^.]{0,80}$", _re.I)
OFFICE_REASON = "Registered as an office, shop or workshop — not a home"


def _says(rx, unless, text: str, back: int) -> bool:
    """`rx` found somewhere without `unless` in the `back` characters before."""
    return any(not unless.search(text[max(0, m.start() - back):m.start()]) for m in rx.finditer(text))


def sale_traps(description: str | None) -> list[str]:
    """Of "tenanted", "office", "use_change" (an office the ad says can be
    turned into a home) and "below_ground": what a sale's own words say."""
    d = " ".join((description or "").split())
    out = []
    if _says(_TENANT, _NOT_TENANT, d, 40) or _says(_YIELD, _NOT_YIELD, d, 45):
        out.append("tenanted")
    if _says(_OFFICE, _NOT_OFFICE, d, 80):
        out.append("use_change" if _USE_CHANGE.search(d) else "office")
    if _says(_BELOW, _NOT_BELOW, d, 90):
        out.append("below_ground")
    return out


def stamp_sale_traps(listing: dict) -> list[str]:
    """Before scoring a sale: an office is excluded, a flat whose floor isn't
    stated but is below street level in the text gets floor −1 (capped at 55,
    out of the user's criteria). "tenanted" and "use_change" stay visible as
    text_flags (stamp_text_flags) — a warning, not a reason to hide."""
    # Its own exclusion from an earlier pass is made again below, or lifted.
    for k in ("_excluded", "excluded"):
        if listing.get(k + "_reason") == OFFICE_REASON:
            listing.pop(k, None)
            listing.pop(k + "_reason", None)
    listing.pop("is_office", None)
    traps = sale_traps(listing.get("description"))
    if "office" in traps:
        listing["is_office"] = True
    if "below_ground" in traps and listing.get("floor_n") is None:
        listing.update(floor_n=-1, floor_label="Seminterrato", is_below_ground=True, is_ground_floor=False)
    return traps


def apply_absolute_value_gate(score_total: float, ask_psqm: float, sqm: float) -> tuple[int, bool]:
    """
    Hard score ceiling for small, very expensive listings.

    Prevents overpriced micro-flats from scoring highly even when they look
    attractive vs. local comps — comps in premium zones are themselves expensive.
    Only activates for listings < 60 m².

    Tiers (first match wins):
      ask_psqm ≥ 7 000                  → ceiling 55  (any small flat at this price)
      ask_psqm ≥ 5 800 AND sqm ≤ 58     → ceiling 65  (e.g. €6 154/m² at 52 m²)
      ask_psqm ≥ 5 000 AND sqm ≤ 45     → ceiling 70  (tiny flat, still expensive)

    Returns (final_score, gate_applied).
    """
    if ask_psqm <= 0 or sqm <= 0 or sqm >= 60:
        return round(score_total), False

    if ask_psqm >= 7000:
        ceiling = 55
    elif ask_psqm >= 5800 and sqm <= 58:
        ceiling = 65
    elif ask_psqm >= 5000 and sqm <= 45:
        ceiling = 70
    else:
        return round(score_total), False

    capped = min(round(score_total), ceiling)
    applied = capped < round(score_total)
    return capped, applied


# ── Corporate / short-term rental detection ─────────────────────────────────
#
# Some agencies in Milan systematically charge a premium for furnished /
# short-term / serviced apartments. The price is fair *for that product*
# (flexible contracts, all-inclusive, business travelers) but it's NOT a
# bargain for a standard long-term renter. We flag these so they don't sneak
# into Hidden Gem / Good Value badges and we cap their composite score.

CORPORATE_RENTAL_AGENCIES: set[str] = {
    'spacest', 'spacest.com', 'roomless',
    'milano monolocali',
    'dovevivo',
    'homy', 'homy.it',
    'serviced apartment',
    'corporate housing',
    'short let',
    'short stay',
    'temporary milano',
    'affitti brevi',
    'milano short stay',
    'urban campus',
    'the social hub',
    'aparto',
    'camplus',
    'collegium',
    'milano studio rent',
    'milano transfer',
    'milano luxury',
    'tempoaffitti',
    'safestays',
    'housinganywhere',
    'the best rent',
    # Mid-term furnished platform for expats; its price can change by month
    # (2026-12-13: Via Mantova 17 seen at EUR 1,050, now EUR 3,100).
    'spotahome',
}


_CORPORATE_OVERRIDE_IDS: set[str] | None = None

def _load_corporate_overrides() -> set[str]:
    """
    Load `corporate_overrides.json` once. The file lets the user manually
    flag listings as corporate when the scrapers fail to capture agency_name
    (Idealista currently has 0 % agency-name coverage). Format:
        { "ids": ["id_35604324", "id_xxxxxxxx", ...] }
    Lookups are case-sensitive and match the listing's `id` field exactly.
    """
    global _CORPORATE_OVERRIDE_IDS
    if _CORPORATE_OVERRIDE_IDS is not None:
        return _CORPORATE_OVERRIDE_IDS
    try:
        from pathlib import Path
        import json as _json
        p = Path(__file__).parent / "corporate_overrides.json"
        if p.exists():
            data = _json.loads(p.read_text())
            ids = data.get("ids") if isinstance(data, dict) else data
            _CORPORATE_OVERRIDE_IDS = set(map(str, ids or []))
        else:
            _CORPORATE_OVERRIDE_IDS = set()
    except Exception:
        _CORPORATE_OVERRIDE_IDS = set()
    return _CORPORATE_OVERRIDE_IDS


def is_corporate_rental(listing: dict) -> bool:
    """
    True when:
      - the listing's agency name matches a known corporate operator, OR
      - the listing's id appears in `corporate_overrides.json` (manual list
        for cases where the scraper missed the agency name).
    """
    lid = str(listing.get("id", ""))
    if lid and lid in _load_corporate_overrides():
        return True
    agency = (listing.get('agency_name') or '').lower().strip()
    if not agency:
        return False
    return any(corp in agency for corp in CORPORATE_RENTAL_AGENCIES)


def has_corporate_rental_signals(listing: dict) -> bool:
    """
    Detect corporate rental from listing description / title text patterns.
    Requires 2+ signals to fire (one alone is too noisy).
    Operates on `description` and `title` if either is present — both fields
    are optional in our scrape, so this is a no-op when text is missing.
    """
    desc  = (listing.get('description') or '').lower()
    title = (listing.get('title')       or '').lower()
    text  = desc + ' ' + title
    if not text.strip():
        return False
    signals = (
        'minimo mesi', 'massimo mesi',
        'medium term', 'medium-term',
        'short term',  'short-term',
        'corporate',   'serviced',
        'all inclusive', 'all-inclusive',
        'utenze incluse', 'wifi incluso',
        'mensile', 'monthly stay',
        'business travelers', 'digital nomad',
        'minimo 1 mese', 'da 1 mese',
        'temporary',
    )
    hits = sum(1 for s in signals if s in text)
    return hits >= 2


def compute_effective_rent(listing: dict) -> dict:
    """
    Real monthly cost: base rent + condo fees + bundled utilities.
    Field-name shims:
      base_rent  ← `rent_mo` (preferred) or `price`
      condo      ← `spese_condominiali` (Italian) or `condominium_fees`
      utilities  ← `utilities_mo` (rare in our scrape)
    Fees count as stated up to half the rent (_stated_condo's rule); above
    it, almost always a yearly figure typed as monthly, 15 % of the rent.
    Until 2026-12-24 the line was 30 %: Casa.it 54633207, €1,800 + €600,
    showed as €2,070 a month, like 172 other rentals.
    """
    try:
        base_rent = float(listing.get('rent_mo') or listing.get('price') or 0) or 0
    except (TypeError, ValueError):
        base_rent = 0
    try:
        condo = float(listing.get('spese_condominiali')
                      or listing.get('condominium_fees') or 0) or 0
    except (TypeError, ValueError):
        condo = 0
    try:
        utilities = float(listing.get('utilities_mo') or 0) or 0
    except (TypeError, ValueError):
        utilities = 0

    if base_rent > 0 and condo > base_rent * 0.50:
        condo = base_rent * 0.15

    effective = base_rent + condo + utilities
    sqm = listing.get('sqm') or 0
    try:
        sqm = float(sqm)
    except (TypeError, ValueError):
        sqm = 0
    return {
        'effective_rent_mo':   round(effective, 2) if effective else None,
        'effective_psqm_rent': round(effective / sqm, 2) if (effective and sqm) else None,
        'condo_pct_of_rent':   round(condo / base_rent * 100, 1) if base_rent else 0,
    }


CORPORATE_CEILING = 75


def compute_effective_psqm(listing: dict) -> float:
    """
    Real €/m²/month including mandatory condo fees. Caps condo at 20 % of
    rent so a stray data error doesn't blow up the comps comparison.
    Falls back to the listing's existing `ask_psqm` when rent or sqm are
    unavailable.
    """
    try:
        rent = float(listing.get("rent_mo") or listing.get("price") or 0) or 0
    except (TypeError, ValueError):
        rent = 0
    try:
        sqm = float(listing.get("sqm") or 0) or 0
    except (TypeError, ValueError):
        sqm = 0
    if not rent or not sqm:
        try:
            return float(listing.get("ask_psqm") or 0) or 0
        except (TypeError, ValueError):
            return 0
    try:
        condo = float(listing.get("spese_condominiali")
                      or listing.get("condominium_fees") or 0) or 0
    except (TypeError, ValueError):
        condo = 0
    condo_capped = min(condo, rent * 0.20)
    return round((rent + condo_capped) / sqm, 2)


def _stated_condo(listing: dict) -> float:
    """Condo fees as stated, unless above half the rent — almost always a
    yearly figure typed as monthly (the dashboard flags those too)."""
    try:
        rent = float(listing.get("rent_mo") or listing.get("price") or 0) or 0
        condo = float(listing.get("spese_condominiali") or listing.get("condominium_fees") or 0) or 0
    except (TypeError, ValueError):
        return 0.0
    return condo if (rent and 0 < condo <= rent * 0.5) else 0.0


def _stated_heating(listing: dict) -> float:
    """Heating billed apart, unless above half the rent: agencies type
    placeholders there (Immobiliare 132531046: €178,956,971 a month — the
    site's maximum, 2,147,483,647 a year), which overflowed the comparison
    and failed whole Supabase batches (2026-10-22/24)."""
    try:
        rent = float(listing.get("rent_mo") or listing.get("price") or 0) or 0
        heating = float(listing.get("heating_mo") or 0) or 0
    except (TypeError, ValueError):
        return 0.0
    return heating if (rent and 0 < heating <= rent * 0.5) else 0.0


def zone_condo_psqm(pool: list) -> tuple[dict, float]:
    """({omi_zona: median stated condo €/m²}, city median) from the listings
    that state their fees; zones with fewer than 15 fall back to the city."""
    import statistics
    per_zone: dict = {}
    for l in pool:
        c, sqm = _stated_condo(l), l.get("sqm") or 0
        if c and sqm:
            per_zone.setdefault(l.get("omi_zona"), []).append(c / float(sqm))
    every = [v for vs in per_zone.values() for v in vs]
    city = statistics.median(every) if every else 2.8
    return {z: statistics.median(v) for z, v in per_zone.items() if len(v) >= 15}, city


def compute_total_psqm(listing: dict, zone_med: dict, city_med: float) -> float:
    """€/m²/month the renter actually pays: rent + condo + heating billed
    apart. No stated condo → the zone's median (the comparison only)."""
    try:
        rent = float(listing.get("rent_mo") or listing.get("price") or 0) or 0
        sqm = float(listing.get("sqm") or 0) or 0
    except (TypeError, ValueError):
        rent = sqm = 0
    if not rent or not sqm:
        try:
            return float(listing.get("ask_psqm") or 0) or 0
        except (TypeError, ValueError):
            return 0
    if listing.get("condo_included") is True:
        condo = 0.0
    else:
        condo = _stated_condo(listing) or zone_med.get(listing.get("omi_zona"), city_med) * sqm
    heating = _stated_heating(listing)
    return round((rent + condo + heating) / sqm, 2)


def get_condo_fee_flag(listing: dict) -> str | None:
    """
    Flag when condo fees significantly inflate the effective rent.
      ≥ 20 % of rent  → 'high_condo_fees'
      ≥ 12 % of rent  → 'elevated_condo_fees'
      otherwise       → None
    """
    try:
        rent = float(listing.get("rent_mo") or listing.get("price") or 0) or 0
    except (TypeError, ValueError):
        rent = 0
    try:
        condo = float(listing.get("spese_condominiali")
                      or listing.get("condominium_fees") or 0) or 0
    except (TypeError, ValueError):
        condo = 0
    if rent <= 0 or condo <= 0:
        return None
    pct = condo / rent
    if pct >= 0.20:
        return "high_condo_fees"
    if pct >= 0.12:
        return "elevated_condo_fees"
    return None


# ── Composite score ───────────────────────────────────────────────────────────

def score_rental(listing: dict, all_listings: list, settings: dict | None = None,
                 comps_index: dict | None = None) -> dict:
    """
    Score a single rental listing.

    Comps benchmark is built from all_listings using comps_engine.
    comps_index: build_comps_index(all_listings), shared across a run.
    Returns a dict of score fields to be merged into the listing.
    """
    if settings is None:
        settings = _load_settings()

    # Consolidated suspect-listing gate. Catches is_fake +
    # is_misrepresented_address + is_outside_city + is_auction +
    # is_nuda_proprieta. Mutates in place + returns an empty dict;
    # score_all merges {**l, **s} so the mutation survives.
    if _apply_exclusion_gates(listing):
        return {}

    w_price = settings.get("w_price", 0.40)
    w_prop  = settings.get("w_property", 0.30)
    w_loc   = settings.get("w_location", 0.20)
    w_pen   = settings.get("w_penalty", 0.10)

    ask_psqm = listing.get("ask_psqm") or 0
    rent_mo  = listing.get("rent_mo")  or 0
    sqm      = listing.get("sqm")      or 0

    # ── Sub-scores ─────────────────────────────────────────────────────────────
    prop_s = property_score(listing, settings)
    geo_s  = listing.get("geo_score")
    loc_s  = geo_s if geo_s is not None else 50
    pen_s  = penalty_score(listing, settings)

    # ── LDI (computed once — used for boost and labelling) ─────────────────────
    ldi_score = get_ldi(listing)
    # Multiplicative bonus: 0 % at LDI≤50, up to +10 % at LDI=100
    ldi_bonus = max(0.0, (ldi_score - 50) / 50 * 0.10)

    # ── Comps benchmark ────────────────────────────────────────────────────────
    comps = get_comps_benchmark(
        listing, all_listings,
        radii=tuple(settings.get("radii", [500, 800, 1200])),
        min_comps=int(settings.get("min_comps", 5)),
        settings=settings,     # rental benchmark switches (comps_engine.RENT_BENCHMARK_DEFAULTS)
        index=comps_index,
        want_comp_ids=not listing.get("is_stale"),   # dashboard's comparable-flats list
    )

    delta_pct      = comps.get("delta_pct")
    blended_median = comps.get("blended_median")
    confidence     = comps.get("confidence", 0)

    price_z = None   # discount in units of its uncertainty — drives the labels
    price_suspect = False
    if delta_pct is not None and blended_median is not None and blended_median > 0:
        sigma = price_sigma(comps, settings)
        price_z = delta_pct / sigma
        if settings.get("price_curve") == "smooth":
            pvc_s = price_score_smooth(delta_pct, sigma, settings)
        else:
            pvc_s = price_vs_comps_score(delta_pct, rent_mo, blended_median, sqm, settings)
        delta_label_pct = round(delta_pct * 100, 1)
        if (settings.get("rent_price_suspect_neutral")
                and delta_label_pct < settings.get("rent_label_delta_floor", -30.0)):
            pvc_s = 50.0
            price_suspect = True
        # Log extremes for debugging
        if pvc_s in (0.0, 100.0):
            print(
                "[score-debug] "
                f"id={listing.get('id', '?')} "
                f"ask_psqm={ask_psqm} "
                f"blended_median={blended_median} "
                f"delta_pct={delta_pct:.3f} "
                f"pvc_score={pvc_s:.1f} "
                f"n_comps={comps['n_comps']} "
                f"source={comps['benchmark_source']}",
                file=sys.stderr,
            )
    else:
        pvc_s = 50.0          # neutral when no benchmark
        delta_label_pct = None

    # The old LDI boost on top of the price score changed no rental's score
    # (2026-10-14: 0 of 9,958) — removed; field kept for the dashboard.
    boosted_price_score = round(pvc_s)

    # ── Composite ──────────────────────────────────────────────────────────────
    total_raw = round(
        boosted_price_score * w_price
        + prop_s  * w_prop
        + loc_s   * w_loc
        + pen_s   * w_pen
    )
    total_raw = max(0, min(100, total_raw))

    cap_reasons = []
    # Property quality gate: sparse/poor property data caps the total at 75
    if prop_s < 40 and total_raw > 75:
        total_raw = 75
        cap_reasons.append("property below 40 → max 75")

    # Price ceiling: overpriced listings cannot score above a ceiling regardless
    # of how good the property or location is.
    if delta_label_pct is not None:
        total = apply_price_ceiling(total_raw, delta_label_pct)
        if total < total_raw:
            cap_reasons.append(f"priced above nearby flats → max {total}")
    else:
        total = total_raw

    # Below-ground hard cap: seminterrato/interrato cannot score above 55
    # regardless of price or location — the habitat is fundamentally compromised.
    _fn = listing.get("floor_n")
    if _fn is not None and _fn < 0 and total > 55:
        total = 55
        cap_reasons.append("below ground → max 55")

    # Absolute value gate: overpriced small flats in premium zones
    total, _gate_applied = apply_absolute_value_gate(total, ask_psqm, sqm)
    listing["_absolute_value_gate_applied"] = bool(_gate_applied)
    if _gate_applied:
        cap_reasons.append(f"small flat at a premium €/m² → max {total}")

    # Corporate / short-term rental detection — cap at 75 and disqualify badges.
    _is_corp = is_corporate_rental(listing) or has_corporate_rental_signals(listing)
    listing["_is_corporate_rental"] = bool(_is_corp)
    listing["_corporate_ceiling_applied"] = False
    if _is_corp and total > CORPORATE_CEILING:
        listing["_corporate_ceiling_applied"] = True
        total = CORPORATE_CEILING
        cap_reasons.append(f"short-let / corporate rental → max {CORPORATE_CEILING}")

    # Effective rent (base + condo + bundled utilities) — what the renter
    # actually pays each month, useful when condo fees are non-trivial.
    _eff = compute_effective_rent(listing)
    listing["effective_rent_mo"]   = _eff["effective_rent_mo"]
    listing["effective_psqm_rent"] = _eff["effective_psqm_rent"]
    listing["condo_pct_of_rent"]   = _eff["condo_pct_of_rent"]

    score_was_capped = total < total_raw

    # ── Labels ─────────────────────────────────────────────────────────────────
    if delta_pct is not None:
        # delta_label_pct already computed above
        if abs(delta_label_pct) < 0.5:
            comps_label = "at comps median"
        elif delta_label_pct > 0:
            comps_label = f"+{delta_label_pct:.1f}% above comps"
        else:
            comps_label = f"{delta_label_pct:.1f}% below comps"
    else:
        comps_label = None

    # ── Confidence label ───────────────────────────────────────────────────────
    if confidence >= 70:
        conf_label = "High"
    elif confidence >= 40:
        conf_label = "Medium"
    else:
        conf_label = "Low"

    # Keep backward-compat vs_omi fields for listings that have them
    omi_mid   = listing.get("omi_loc_mid")
    omi_fascia = listing.get("omi_fascia") or "B"
    if omi_mid and omi_mid > 0 and ask_psqm > 0:
        vs_omi_pct = round((ask_psqm - omi_mid) / omi_mid * 100, 1)
        if abs(vs_omi_pct) < 0.5:
            vs_omi_label = "at OMI"
        elif vs_omi_pct > 0:
            vs_omi_label = f"+{vs_omi_pct:.1f}% above OMI"
        else:
            vs_omi_label = f"{vs_omi_pct:.1f}% below OMI"
    else:
        vs_omi_pct   = None
        vs_omi_label = None

    # Suggested rent from OMI, adjusted for size + condition.
    # Without these coefficients a 30 m² studio in da_ristrutturare and a
    # 90 m² ottimo flat in the same zone would suggest the same €/m²/mo —
    # which is wrong. _surface_coeff and _condition_coeff are the same
    # multipliers score_sale_listing uses for estimated_yield_pct.
    suggested_rent_mo   = None
    suggested_rent_psqm = None
    if omi_mid and omi_mid > 0 and sqm and sqm > 0:
        surf_c = _surface_coeff(sqm)
        cond_c = _condition_coeff(listing.get("condition", ""))
        adjusted_psqm = omi_mid * surf_c * cond_c
        suggested_rent_mo   = int(round(adjusted_psqm * sqm / 25) * 25)
        suggested_rent_psqm = round(adjusted_psqm, 1)

    # ── Good Value / Hidden Gem (see rental_labels and the rent_* settings) ──
    _good_value, _hidden_gem = rental_labels(
        listing, price_z, delta_label_pct, comps, prop_s, round(loc_s), pen_s, settings)

    return {
        # Comps fields
        "comps_median":          comps.get("median"),
        "comps_p40":             comps.get("p40"),
        "comps_p60":             comps.get("p60"),
        "comps_n":               comps.get("n_comps", 0),
        "comps_radius_m":        comps.get("radius_used"),
        "comps_source":          comps.get("benchmark_source"),
        "comps_confidence":      confidence,
        "comps_conf_label":      conf_label,
        "comps_delta_pct":       delta_label_pct,
        "comps_label":           comps_label,
        "comps_condition_group": comps.get("condition_group"),
        "comps_adjusted":        bool(comps.get("adjusted")),
        # Sub-scores
        "score_price":         round(pvc_s),
        "score_property":      prop_s,
        "score_location":      round(loc_s),
        "score_penalty":       pen_s,
        "score_geo":           geo_s,
        "score_total":         total,
        # LDI + boost + ceiling
        "ldi_score":           ldi_score,
        "ldi_bonus":           round(ldi_bonus, 3),   # fraction 0–0.10
        "boosted_price_score": boosted_price_score,
        "score_was_capped":    score_was_capped or bool(cap_reasons),
        "score_cap_reason":    "; ".join(cap_reasons) or None,
        "price_suspect":       price_suspect,
        "comps_ids":           comps.get("comp_ids") or None,
        # Gem flags
        "hidden_gem":          _hidden_gem,
        "good_value":          _good_value,
        "price_z":             round(price_z, 2) if price_z is not None else None,
        # Back-compat fields (kept for dashboard display / OMI context)
        "vs_omi_pct":          vs_omi_pct,
        "vs_omi_rent_pct":     vs_omi_pct,
        "vs_omi_label":        vs_omi_label,
        "suggested_rent_mo":   suggested_rent_mo,
        "suggested_rent_psqm": suggested_rent_psqm,
        "omi_fallback":        comps.get("benchmark_source") in ("omi_only", "none"),
        # Legacy names (score_physical / score_rent kept for dashboard compat)
        "score_physical":      prop_s,
        "score_rent":          round(pvc_s),
        "score_value":         None,
        "score_fascia":        None,
    }


# ── Surface / condition coefficients (needed for estimated yield) ────────────

def _surface_coeff(sqm: int) -> float:
    if sqm < 50:    return 1.20
    if sqm <= 85:   return 1.00
    if sqm <= 115:  return 0.90
    if sqm <= 145:  return 0.82
    return 0.75


def _condition_coeff(condition: str) -> float:
    c = (condition or "").lower()
    if any(k in c for k in ("ristrutturato", "ottimo", "nuovo", "eccellente")):
        return 1.00
    if any(k in c for k in ("da ristrutturare", "fatiscente")):
        return 0.70
    return 0.85


# ── Sale penalty score ───────────────────────────────────────────────────────

def penalty_score_sale(listing: dict, settings: dict) -> int:
    """
    Sale-specific penalty score (starts at 100, counts down).
    Identical to the rental version plus one sale-specific deduction:
      ask_psqm > omi_compr_max × 1.3  → −20 pts (significantly above OMI ceiling)
    """
    score = penalty_score(listing, settings)

    # Sale-specific: significantly above OMI purchase ceiling
    ask_psqm    = listing.get("ask_psqm") or 0
    omi_compr_max = listing.get("omi_compr_max")
    if ask_psqm > 0 and omi_compr_max and ask_psqm > omi_compr_max * 1.3:
        score -= 20

    return max(0, score)


# ── Hidden Gem / Good Value — sale versions ───────────────────────────────────

def is_sale_hidden_gem(listing: dict, settings: dict | None = None) -> bool:
    if settings is None:
        settings = _load_settings()
    delta = listing.get("comps_sale_delta_pct")
    return (
        (listing.get("score_total") or 0)                                      >= settings.get("gem_total_min",      72)   and
        (listing.get("ldi_score") or 0)                                        >= settings.get("gem_ldi_min",         65)   and
        delta is not None and delta                                            <= settings.get("gem_delta_max",       -8.0) and
        (listing.get("score_property") or listing.get("score_physical") or 0) >= settings.get("gem_property_min",    50)   and
        (listing.get("score_location") or 0)                                   >= settings.get("gem_location_min",    45)   and
        (listing.get("comps_sale_confidence") or 0)                            >= settings.get("gem_confidence_min",  40)   and
        (listing.get("score_penalty") or 0)                                    >= settings.get("gem_penalty_min",     70)
    )


def is_sale_good_value(listing: dict, settings: dict | None = None) -> bool:
    if settings is None:
        settings = _load_settings()
    delta = listing.get("comps_sale_delta_pct")
    return (
        not is_sale_hidden_gem(listing, settings)                                  and
        (listing.get("score_total") or 0)                                      >= settings.get("gv_total_min",      65)   and
        (listing.get("ldi_score") or 0)                                        >= settings.get("gv_ldi_min",         45)   and
        delta is not None and delta                                            <= settings.get("gv_delta_max",       -5.0) and
        (listing.get("score_property") or listing.get("score_physical") or 0) >= settings.get("gv_property_min",    40)   and
        (listing.get("score_location") or 0)                                   >= settings.get("gv_location_min",    35)   and
        (listing.get("comps_sale_confidence") or 0)                            >= settings.get("gv_confidence_min",  30)   and
        (listing.get("score_penalty") or 0)                                    >= settings.get("gv_penalty_min",     55)
    )


# ── Composite sale score ──────────────────────────────────────────────────────

def score_sale_listing(listing: dict, all_listings: list, settings: dict | None = None,
                       comps_index: dict | None = None) -> dict:
    """
    Score a single sale listing.

    Mirrors score_rental() but uses:
      • ask_psqm as purchase €/m² (not rent €/m²/month)
      • omi_compr_mid as OMI anchor (not omi_loc_mid)
      • comps_sale_* field names in output
      • sale-specific penalty (OMI ceiling breach)
      • estimated_yield_pct as informational field
    """
    if settings is None:
        settings = _load_settings()

    # Consolidated suspect-listing gate. Catches is_fake +
    # is_misrepresented_address + is_outside_city + is_auction +
    # is_nuda_proprieta — single point of truth shared with score_rental.
    # The row still gets emitted (with score_total=0 + _excluded=True)
    # rather than returning None so the Data-Quality panel can surface
    # what got rejected.
    if _apply_exclusion_gates(listing):
        return listing

    # Sale-only gate: sub-floor price (mislabelled rentals / data errors).
    # apply_price_floor_gate already sets _excluded + _price_floor_reason;
    # we still zero the sub-scores below for visual consistency with the
    # other gates above.
    def _excluded_zero(reason: str) -> dict:
        listing["score_total"]    = 0
        listing["score_price"]    = 0
        listing["score_property"] = 0
        listing["score_location"] = 0
        listing["score_penalty"]  = 0
        listing["hidden_gem"]     = False
        listing["good_value"]     = False
        listing["_excluded"]      = True
        listing["_excluded_reason"] = reason
        return listing

    if apply_price_floor_gate(listing):
        return _excluded_zero(listing.get("_price_floor_reason")
                              or "Below per-city €/m² floor")

    w_price = settings.get("w_price",    0.45)
    w_prop  = settings.get("w_property", 0.25)
    w_loc   = settings.get("w_location", 0.20)
    w_pen   = settings.get("w_penalty",  0.10)

    ask_psqm = listing.get("ask_psqm") or 0
    price    = listing.get("price")    or 0
    sqm      = listing.get("sqm")      or 0

    # ── Sub-scores ──────────────────────────────────────────────────────────────
    prop_s = property_score(listing, settings)
    geo_s  = listing.get("geo_score")
    loc_s  = geo_s if geo_s is not None else 50
    pen_s  = penalty_score_sale(listing, settings)

    # ── LDI ─────────────────────────────────────────────────────────────────────
    ldi_score = get_ldi(listing)
    ldi_bonus = max(0.0, (ldi_score - 50) / 50 * 0.10)

    # ── Comps benchmark (sale mode) ─────────────────────────────────────────────
    comps = get_comps_benchmark(
        listing, all_listings,
        radii=tuple(settings.get("radii", [500, 800, 1200])),
        min_comps=int(settings.get("min_comps", 5)),
        mode='sale',
        index=comps_index,
    )

    delta_pct      = comps.get("delta_pct")
    blended_median = comps.get("blended_median")
    confidence     = comps.get("confidence", 0)

    if delta_pct is not None and blended_median is not None and blended_median > 0:
        # For sales the "monthly amount" concept doesn't apply — we use the
        # total purchase price difference for the €-impact adjustment.
        # Pass price as rent_mo and blended_median*sqm as the blended total
        # so the existing asymmetric formula works correctly.
        pvc_s = price_vs_comps_score(delta_pct, price, blended_median, sqm, settings)
        delta_label_pct = round(delta_pct * 100, 1)
        if pvc_s in (0.0, 100.0):
            print(
                "[score-debug-sale] "
                f"id={listing.get('id', '?')} ask_psqm={ask_psqm} "
                f"blended_median={blended_median} delta_pct={delta_pct:.3f} "
                f"pvc_score={pvc_s:.1f} n={comps['n_comps']} src={comps['benchmark_source']}",
                file=sys.stderr,
            )
    else:
        pvc_s = 50.0
        delta_label_pct = None

    # ── LDI boost (only for at-or-below-comps listings in non-premium zones) ────
    # Same per-city percentile cutoff as the rental scorer above.
    _omi_compr_s = listing.get("omi_compr_mid") or 0
    _boost_max_s = _get_ldi_boost_threshold(listing.get("city", "milano"))
    if delta_pct is not None and delta_pct <= 0 and _omi_compr_s <= _boost_max_s:
        boosted_price_score = round(min(100.0, pvc_s * (1 + ldi_bonus)))
    else:
        boosted_price_score = round(pvc_s)

    # ── Composite ───────────────────────────────────────────────────────────────
    total_raw = round(
        boosted_price_score * w_price
        + prop_s  * w_prop
        + loc_s   * w_loc
        + pen_s   * w_pen
    )
    total_raw = max(0, min(100, total_raw))

    if prop_s < 40:
        total_raw = min(total_raw, 75)

    if delta_label_pct is not None:
        total = apply_price_ceiling(total_raw, delta_label_pct)
    else:
        total = total_raw

    # Below-ground hard cap (sale)
    _fn = listing.get("floor_n")
    if _fn is not None and _fn < 0:
        total = min(total, 55)

    # Absolute value gate: overpriced small flats in premium zones
    total, _gate_applied = apply_absolute_value_gate(total, ask_psqm, sqm)
    listing["_absolute_value_gate_applied"] = bool(_gate_applied)

    score_was_capped = total < total_raw

    # ── Labels ──────────────────────────────────────────────────────────────────
    if delta_pct is not None:
        if abs(delta_label_pct) < 0.5:
            comps_label = "at comps median"
        elif delta_label_pct > 0:
            comps_label = f"+{delta_label_pct:.1f}% above nearby sales"
        else:
            comps_label = f"{delta_label_pct:.1f}% below nearby sales"
    else:
        comps_label = None

    if confidence >= 70:
        conf_label = "High"
    elif confidence >= 40:
        conf_label = "Medium"
    else:
        conf_label = "Low"

    # ── vs OMI purchase benchmark ────────────────────────────────────────────────
    omi_compr_mid = listing.get("omi_compr_mid")
    if omi_compr_mid and omi_compr_mid > 0 and ask_psqm > 0:
        vs_omi_pct = round((ask_psqm - omi_compr_mid) / omi_compr_mid * 100, 1)
        if abs(vs_omi_pct) < 0.5:
            vs_omi_label = "at OMI"
        elif vs_omi_pct > 0:
            vs_omi_label = f"+{vs_omi_pct:.1f}% above OMI"
        else:
            vs_omi_label = f"{vs_omi_pct:.1f}% below OMI"
    else:
        vs_omi_pct   = None
        vs_omi_label = None

    # ── Estimated gross yield (informational only) ───────────────────────────────
    estimated_yield_pct = None
    omi_loc_mid = listing.get("omi_loc_mid")
    if omi_loc_mid and omi_loc_mid > 0 and sqm > 0 and price > 0:
        surf_c = _surface_coeff(sqm)
        cond_c = _condition_coeff(listing.get("condition", ""))
        est_rent_mo = omi_loc_mid * sqm * surf_c * cond_c
        estimated_yield_pct = round((est_rent_mo * 12 / price) * 100, 2)

    # ── Gem flags ────────────────────────────────────────────────────────────────
    _gate_fired = listing.get("_absolute_value_gate_applied", False)
    _loc_s_r = round(loc_s)
    _hidden_gem = (
        not _gate_fired                                                        # gate = not a gem
        and total          >= settings.get("gem_total_min",      72)
        and ldi_score  >= settings.get("gem_ldi_min",         65)
        and delta_label_pct is not None
        and delta_label_pct            <= settings.get("gem_delta_max",       -8.0)
        and prop_s     >= settings.get("gem_property_min",    50)
        and _loc_s_r   >= settings.get("gem_location_min",    45)
        and confidence >= settings.get("gem_confidence_min",  40)
        and pen_s      >= settings.get("gem_penalty_min",     70)
    )
    _good_value = not _hidden_gem and (
        not _gate_fired                                                        # gate = not good value
        and total          >  settings.get("gv_total_min",        65)         # strictly > ceiling
        and ldi_score  >= settings.get("gv_ldi_min",          45)
        and delta_label_pct is not None
        and delta_label_pct            <= settings.get("gv_delta_max",        -5.0)
        and prop_s     >= settings.get("gv_property_min",     40)
        and _loc_s_r   >= settings.get("gv_location_min",     35)
        and confidence >= settings.get("gv_confidence_min",   30)
        and pen_s      >= settings.get("gv_penalty_min",      55)
    )

    return {
        # Comps fields (sale-prefixed)
        "comps_sale_median":     comps.get("median"),
        "comps_sale_p40":        comps.get("p40"),
        "comps_sale_p60":        comps.get("p60"),
        "comps_sale_n":          comps.get("n_comps", 0),
        "comps_sale_radius_m":         comps.get("radius_used"),
        "comps_sale_source":           comps.get("benchmark_source"),
        "comps_sale_confidence":       confidence,
        "comps_sale_conf_label":       conf_label,
        "comps_sale_delta_pct":        delta_label_pct,
        "comps_sale_label":            comps_label,
        "comps_sale_condition_group":  comps.get("condition_group"),
        "comps_sale_adjusted":         bool(comps.get("adjusted")),
        # IDs of the matched comp listings (≤30, sorted by €/m² asc) — used
        # by the detail page to show the actual comps that fed the median.
        "comps_sale_comp_ids":         comps.get("comp_ids", []),
        # Sub-scores
        "score_price":           round(pvc_s),
        "score_property":        prop_s,
        "score_location":        round(loc_s),
        "score_penalty":         pen_s,
        "score_geo":             geo_s,
        "score_total":           total,
        # LDI + boost + ceiling
        "ldi_score":             ldi_score,
        "ldi_bonus":             round(ldi_bonus, 3),
        "boosted_price_score":   boosted_price_score,
        "score_was_capped":      score_was_capped,
        # Gem flags
        "hidden_gem":            _hidden_gem,
        "good_value":            _good_value,
        # OMI purchase context
        "vs_omi_pct":            vs_omi_pct,
        "vs_omi_label":          vs_omi_label,
        # Estimated gross yield (informational)
        "estimated_yield_pct":   estimated_yield_pct,
        "omi_fallback":          comps.get("benchmark_source") in ("omi_only", "none"),
        # Legacy aliases for dashboard compat
        "score_physical":        prop_s,
    }


def score_all_sales(listings: list, settings: dict | None = None) -> list:
    """Score all sale listings, return sorted list."""
    if settings is None:
        settings = _load_settings()

    traps = {id(l): stamp_sale_traps(l) for l in listings}   # before the comps: an office is no comparison
    comps_index = build_comps_index(listings)
    stamp_dup_groups(listings, listings, comps_index)
    assign_condition_hints(listings, comps_index)   # "Buono stato (Idealista)" → the twin's / photos' group
    # One copy says "venduto locato", the other site's copy of the same flat
    # doesn't (24 flats, 2026-12-24 — among them the best "casa vera" of that
    # day): the warning goes to every copy.
    warned: dict = {}
    for l in listings:
        g = l.get("dup_group") or id(l)
        warned.setdefault(g, set())
        if not l.get("is_stale"):
            warned[g].update(k for k in traps[id(l)] if k in ("tenanted", "use_change"))
    scored = []
    for l in listings:
        s = score_sale_listing(l, listings, settings, comps_index)
        merged = {**l, **s}
        # Apply the extreme-underpricing flag AFTER the merge so we see
        # the final score_total + comps_sale_delta_pct in one place.
        # Fake / auction / nuda / price-floor early-return above means
        # we never apply the flag to already-excluded rows (they have
        # score_total=0 and no comps delta — the function is a no-op).
        apply_extreme_underpricing_flag(merged, merged.get("comps_sale_delta_pct"))
        stamp_text_flags(merged, sorted(warned[l.get("dup_group") or id(l)]))
        scored.append(merged)

    scored.sort(key=lambda x: x.get("score_total", 0) or 0, reverse=True)

    # Log null-field coverage
    if scored:
        fields_to_check = [
            "omi_compr_mid", "omi_zona", "omi_fascia",
            "floor_n", "elevator", "is_external", "energy_class",
            "has_balcony", "has_parking", "heating_type",
            "photo_count", "days_on_market", "bathrooms",
            "metro_nearest_dist_m", "geo_score",
            "comps_sale_median", "comps_sale_confidence",
        ]
        n = len(scored)
        nulls = {f: sum(1 for l in scored if l.get(f) is None) for f in fields_to_check}
        missing = [(f, c) for f, c in sorted(nulls.items(), key=lambda x: -x[1]) if c > 0]
        if missing:
            print(f"  [scoring-sale] null-field coverage ({n} listings):", file=sys.stderr)
            for f, c in missing:
                pct = round(c / n * 100)
                print(f"    {f:<35s} {c:4d}/{n} ({pct:3d}% null)", file=sys.stderr)

    return scored


def _property_feature_means(pool: list, settings: dict, comps_index: dict) -> dict:
    """Average property_parts() adjustment per feature over the listings
    that state it — long-term, non-suspect rows (the comps pool), so
    short-let platforms' furnished-everything stock doesn't set the norm."""
    sums: dict = {}
    counts: dict = {}
    for l in pool:
        if id(l) in comps_index["skip"]:
            continue
        for feat, adj in property_parts(dict(l), settings).items():
            sums[feat] = sums.get(feat, 0.0) + adj
            counts[feat] = counts.get(feat, 0) + 1
    return {f: sums[f] / counts[f] for f in sums}


# ── Photo verdicts (photo_eval.py) ────────────────────────────────────────────
PHOTO_EVALS_PATH = data_dir.path("photo_eval_milano.json")   # written by photo_eval.py
PHOTO_FIELDS = ("photo_deal", "photo_confidence", "photo_condition", "photo_kitchen",
                "photo_bathroom", "photo_light", "photo_flags", "photo_note_it",
                "photo_note_en", "photo_read_at", "photo_by_user", "photo_user_note",
                "photo_sonnet_deal", "photo_grade", "photo_bedrooms", "photo_features", "photo_tags")
# Why a listing whose photos show sea, a lake or mountains is hidden (red flag
# "not_in_city"); apply_photo_verdict lifts only an exclusion with this reason.
PHOTO_ELSEWHERE_REASON = "Photos show a place outside the city (sea, lake or mountains)"


def load_photo_evals() -> dict:
    """Sonnet's readings (photo_eval_milano.json), with the user's own
    verdicts on top (photo_feedback_milano.json): theirs wins for that
    listing, as a confident one."""
    try:
        evals = json.loads(PHOTO_EVALS_PATH.read_text())
    except (OSError, ValueError):
        evals = {}
    try:
        from photo_eval import load_feedback
        feedback = load_feedback()
    except Exception:
        feedback = {}
    for lid, fb in feedback.items():
        if fb.get("casa_vera") and lid in evals:
            evals[lid] = {**evals[lid], "casa_vera_user": fb["casa_vera"]}
        if not fb.get("deal"):
            if fb.get("casa_vera") and lid not in evals:
                evals[lid] = {"casa_vera_user": fb["casa_vera"], "fingerprint": fb.get("fingerprint")}
            continue
        base = evals.get(lid) or {}
        evals[lid] = {**base, "deal_check": fb["deal"], "confidence": "high",
                      "grade": fb.get("grade") if fb.get("grade") is not None else base.get("grade"),
                      "fingerprint": base.get("fingerprint") or fb.get("fingerprint"),
                      "by_user": True, "user_note": fb.get("note") or None,
                      "sonnet_deal": base.get("deal_check")}
    return evals


def twin_photo_evals(rows: list, evals: dict) -> dict:
    """One photo verdict per flat. Its copies on two sites (dup_group) were
    read apart and could disagree: 133697902's 23 photos read as a "fake
    bilocale" (contradicts — out of For you), its Idealista copy's 35 as a
    real bedroom, which it has (2026-10-31: 11 sales and 87 rentals split
    like that). Every copy takes the reading of the copy with the most
    photos — the user's own verdict first. Returns evals with those entries
    (via_twin: apply_photo_verdict skips the gallery check, made on the
    copy the reading comes from)."""
    from photo_eval import fingerprint, photo_urls
    groups: dict = {}
    for l in rows:
        if l.get("dup_group") and not l.get("is_stale"):
            groups.setdefault(l["dup_group"], []).append(l)
    out = dict(evals)
    for copies in groups.values():
        if len(copies) < 2:
            continue
        read = []
        for l in copies:
            r = evals.get(str(l.get("id")))
            if r and (r.get("by_user") or r.get("fingerprint") == fingerprint(photo_urls(l))):
                read.append((bool(r.get("by_user")), l.get("photo_count") or len(photo_urls(l)), str(l.get("id")), r))
        if not read:
            continue
        _, _, best_id, best = max(read, key=lambda x: x[:2])
        for l in copies:
            if str(l.get("id")) != best_id:
                out[str(l.get("id"))] = {**best, "via_twin": best_id}
    return out


PHOTO_TAG_POINTS = {
    "bright": 4, "open_view": 3, "big_living": 3, "dual_aspect": 3, "quiet_courtyard": 3, "recently_renovated": 3,
    "high_ceilings": 2, "new_bathroom": 2, "new_kitchen": 2, "big_windows": 2, "big_bedroom": 2, "big_kitchen": 2,
    "new_windows": 2, "air_conditioning": 2, "night_zone_apart": 1, "storage": 1, "armoured_door": 1,
    "bathroom_window": 1, "modern_furniture": 1, "period_features": 1, "smart_entrance": 1, "good_facade": 1,
    "damp": -6, "cracks": -6, "dark": -5, "facing_wall": -4, "cramped": -4, "plan_mismatch": -4,
    "windowless_bathroom": -3, "busy_street": -3, "small_living": -3, "walk_through_rooms": -3, "low_ceilings": -3,
    "exposed_wiring": -3, "shabby_building": -3, "small_bedroom": -2, "small_bathroom": -2, "dated_bathroom": -2,
    "dated_kitchen": -2, "old_windows": -2, "worn_floors": -2, "small_windows": -2, "long_corridor": -1,
    "old_radiators": -1, "dated_furniture": -1, "mismatched_furniture": -1,
}
TERRACE_POINTS = 4


# "Casa vera" (2026-12-13): what the user means by a real home — "un bel
# parquet, un salotto spazioso con grandi finestre, una camera da letto bella
# e giusta, armadi grandi, il bagno bello, un ingresso". Their verdict on 6
# flats: the living room comes first, and a sofa facing the kitchen (units or
# dining table in the living room) is a no however big the room. Computed
# from the reading's "living" checklist (rubric 7), not asked as one grade:
# a 1–5 "home" grade gave 4 to nearly everything. On the user's 6 + the
# model flat (Conca del Naviglio 132342690) this matched every verdict.
#
# Corrected 2026-12-24 on Casa.it 54633207 (Via Adige, grade 8, "no" on the
# card; the user: "come fa a dire questa non è una casa vera"). Three causes:
#  1. the bathroom's window came from the tags, which stop at 8 — half the
#     readings are at that limit, so a good flat lost the point for having too
#     many good things to list. The verdict reads only answers with a key of
#     their own (HOME_KEYS), then the ad's text;
#  2. a resin floor was "other", worth less than laminate;
#  3. nothing compared the verdict with the grade: 47 flats graded 8+ said
#     "no". Points alone can't refuse a flat graded HOME_GRADE or more — only
#     a reason the user gave can (sofa facing the kitchen, small living room,
#     a flag) — and with the points of a "yes" its living room may be normal.
# The same day, Immobiliare 134663967 (one long room, the hob at one end, the
# sofa facing a TV bench by the glass door at the other): "c'è abbastanza
# spazio, magari non dà sì ma dà quasi". The reading only had "apart" or "the
# sofa faces the kitchen"; "far_end" is the answer between — "almost" at best.
# tests/test_casa_vera.py holds the user's own verdicts against these rules.
HOME_GRADE = 8
HOME_KEYS = ("living", "entrance", "wardrobes", "bathroom_window", "grade", "red_flags")
_BATH_WINDOW_RE = _re.compile(
    r"bagn\w*(?:\W+\w+){0,4}\W+finestrat|finestrat\w*(?:\W+\w+){0,2}\W+bagn|bagn\w*(?:\W+\w+){0,3}\W+con\W+finestra", _re.I)
_BATH_BLIND_RE = _re.compile(r"bagn\w*(?:\W+\w+){0,4}\W+(?:ciec[oh]\w*|non\W+finestrat|senza\W+finestr)", _re.I)
_RESIN_RE = _re.compile(r"\bresina\b|microcemento|cemento\s+resinato", _re.I)
CASA_VERA_NO_FLAGS = {"no_living_room", "no_bedroom", "attic", "student_layout", "tiny_kitchen",
                      "basement", "works_needed", "damp"}


def home_answers(r: dict, l: dict | None = None) -> dict:
    """The reading with the verdict's answers completed from what else is
    known — the tags of older readings, then the ad's text: the bathroom's
    window, a resin floor read as "other"."""
    if not (r.get("living") or {}).get("kitchen"):
        return r
    text, tags, lv = (l or {}).get("description") or "", set(r.get("tags") or []), r["living"]
    window = r.get("bathroom_window")
    if window is None:
        window = (True if "bathroom_window" in tags else False if "windowless_bathroom" in tags
                  else None if _BATH_BLIND_RE.search(text) else True if _BATH_WINDOW_RE.search(text) else None)
    floor = lv.get("floor")
    if floor == "other" and _RESIN_RE.search(f"{text} {r.get('note_it') or ''}"):
        floor = "resin"
    return {**r, "bathroom_window": window, "living": {**lv, "floor": floor}}


def casa_vera(r: dict, to_redo: bool = False) -> str | None:
    """"yes" / "almost" / "no" from a rubric-7 reading; None before it.
    to_redo (a flat for sale that needs work, needs_redoing): a "no" becomes
    "redo" when the spaces alone — the kitchen apart, a generous living room,
    its windows, the entrance — would make it a "yes" once redone."""
    lv = r.get("living") or {}
    if not lv.get("kitchen"):
        return None
    flags, points, good = set(r.get("red_flags") or []), _home_points(r), (r.get("grade") or 0) >= HOME_GRADE
    if lv["kitchen"] == "in_living" or lv.get("size") == "small":
        return "no"
    if flags & CASA_VERA_NO_FLAGS or (r.get("grade") or 0) < 6:
        verdict = "no"
    elif points >= 4.5 and (lv.get("size") == "generous" or good) and lv["kitchen"] != "far_end":
        verdict = "yes"
    else:
        verdict = "almost" if points >= 2.5 or good else "no"
    # The floor, the finishes and the wardrobes can be bought with the works;
    # walls, windows and the storey can't.
    if (verdict == "no" and to_redo and lv.get("size") == "generous"
            and lv["kitchen"] != "far_end"
            and not flags & (CASA_VERA_NO_FLAGS - {"works_needed"}) and _home_points(r, redone=True) >= 4.5):
        return "redo"
    return verdict


def _home_points(r: dict, redone: bool = False) -> float:
    lv, window = r.get("living") or {}, home_answers(r).get("bathroom_window")
    pts = {"generous": 2}.get(lv.get("size"), 0)
    pts += 2 if redone else {"parquet": 2, "resin": 2, "laminate": 1, "other": 0.5, "tiles": -1, "terrazzo": -1,
                             "marble": -1}.get(lv.get("floor"), 0)
    pts += {"big": 1, "narrow": -1}.get(lv.get("windows"), 0)
    pts += 1 if window else (-1.5 if window is False else 0)
    return pts + (0.5 if r.get("entrance") else 0) + (0.5 if redone or r.get("wardrobes") == "large" else 0)


def needs_redoing(l: dict, r: dict) -> bool:
    """A flat for sale that needs work: its ad says so, or its photos do.
    Buying, that is a price to add, not a reason to rule it out as in renting
    (2026-12-24)."""
    if l.get("rent_mo") or "sale" not in str(l.get("source") or ""):
        return False
    return (condition_group(l) == "needs_work" or "works_needed" in (r.get("red_flags") or [])
            or (r.get("condition") or 9) <= 2)


def photo_tag_points(r: dict, cap: float = 15) -> float | None:
    """A reading's tag points (None before rubric v5 / no tags)."""
    tags = r.get("tags")
    if tags is None:
        return None
    pts = sum(PHOTO_TAG_POINTS.get(k, 0) for k in tags) + (TERRACE_POINTS if (r.get("features") or {}).get("terrace") else 0)
    return max(-cap, min(cap, pts))


def _photo_features(r: dict, to_redo: bool = False, l: dict | None = None) -> dict | None:
    """The reading's features plus, from rubric 7, the living-room checklist
    and the casa vera verdict — inside photo_features, a JSON column online
    already, so no Supabase migration."""
    f, r = dict(r.get("features") or {}), home_answers(r, l)
    if r.get("living"):
        f.update(living=r["living"], entrance=r.get("entrance"), wardrobes=r.get("wardrobes"),
                 bathroom_window=r.get("bathroom_window"), casa_vera=casa_vera(r, to_redo))
    if r.get("casa_vera_user"):                  # the user's own verdict wins
        f.update(casa_vera=r["casa_vera_user"], casa_vera_by_user=True)
    # Online for years: the verdict stays in Details, the card and the filter
    # leave it out (dashboard homeVerdict).
    from focus_areas import old_ad
    since = old_ad(l) if l and f else None
    if since:
        f["old_ad"] = since
    return f or None


def apply_photo_verdict(l: dict, evals: dict, cap: int, grade_max: float = 4,
                        grade_points: float = 0, w_property: float = 0.25,
                        tag_mean: float | None = None, tag_max: float = 15) -> None:
    """Stamp what the photos showed (photo_* fields) when the answer is for
    the listing's current photos; a confident "contradicts" (or photos that
    may be of another flat) strips the deal label and caps the score at
    `cap` (reason in score_cap_reason); photos of a place outside the city
    exclude the listing."""
    for k in PHOTO_FIELDS:
        l.pop(k, None)
    # Its own reasons from an earlier pass go first: sales keep the row's
    # score_cap_reason between passes, and "photos contradict the deal → max
    # 69" piled up dozens of times (4.5k characters, 74 sales, 2026-10-25).
    kept = [x for x in (l.get("score_cap_reason") or "").split("; ")
            if x and not x.startswith(("photos contradict", "photos graded", "you judged the photos",
                                       "photos may show"))]
    l["score_cap_reason"] = "; ".join(kept) or None
    # An exclusion the photos made last pass is the photos' to make again.
    for k in ("_excluded", "excluded"):
        if l.get(k + "_reason") == PHOTO_ELSEWHERE_REASON:
            l.pop(k, None)
            l.pop(k + "_reason", None)
    r = evals.get(str(l.get("id")))
    if not r:
        return
    from photo_eval import fingerprint, photo_urls
    # The user's verdict is on the flat, whatever its gallery looks like now
    # (id_37131214: judged on 18 Oct, gallery changed since — the verdict
    # carried the old fingerprint, so neither it nor Sonnet's new reading
    # applied, and it stayed a Hidden Gem at 89).
    if not r.get("by_user") and not r.get("via_twin") and r.get("fingerprint") != fingerprint(photo_urls(l)):
        return                       # photos changed since: wait for a re-read
    l.update({
        "photo_deal": r.get("deal_check"), "photo_confidence": r.get("confidence"),
        "photo_condition": r.get("condition"), "photo_kitchen": r.get("kitchen"),
        "photo_bathroom": r.get("bathroom"), "photo_light": r.get("light"),
        "photo_flags": r.get("red_flags") or [], "photo_note_it": r.get("note_it"),
        "photo_note_en": r.get("note_en"), "photo_read_at": r.get("read_at"),
        "photo_by_user": r.get("by_user") or None, "photo_user_note": r.get("user_note"),
        "photo_sonnet_deal": r.get("sonnet_deal") if r.get("by_user") else None,
        "photo_grade": r.get("grade"),
        "photo_bedrooms": r.get("bedrooms"),
        "photo_features": _photo_features(r, needs_redoing(l, r), l),
        "photo_tags": r.get("tags") or None,
    })
    # Bedrooms the site doesn't state: Sonnet's count from photos, plan and
    # description (bedrooms_from "photos" — a listing page's own figure
    # replaces it, listing_details.apply_details).
    if isinstance(r.get("bedrooms"), int) and (l.get("bedrooms") is None or l.get("bedrooms_from") == "photos"):
        l["bedrooms"], l["bedrooms_from"] = r["bedrooms"], "photos"
    # What the photos show counts in the property score, both ways: a 9/10
    # adds grade_points, a 4/10 takes them off (2026-10-25, Immobiliare
    # 125803325: 8.5/10, renovated, real bedroom — and property 51, since
    # photos could only ever cap). Never above a cap already applied.
    g = r.get("grade")
    if grade_points and isinstance(g, (int, float)) and l.get("score_property") is not None:
        adj = max(-1.0, min(1.0, (g - 6.5) / 2.5)) * grade_points
        new_prop = max(0, min(100, round(l["score_property"] + adj)))
        d_total = (new_prop - l["score_property"]) * w_property
        l["score_property"] = new_prop
        if d_total < 0 or not l.get("score_was_capped"):
            l["score_total"] = max(0, min(100, round((l.get("score_total") or 0) + d_total)))
    # What the tags say (rubric v5) — light, a terrace, damp… — centred on the
    # mean of all tagged readings (photo_tags_score).
    pts = photo_tag_points(r, tag_max) if tag_mean is not None else None
    if pts is not None and l.get("score_property") is not None:
        adj = pts - tag_mean
        new_prop = max(0, min(100, round(l["score_property"] + adj)))
        d_total = (new_prop - l["score_property"]) * w_property
        l["score_property"] = new_prop
        if d_total < 0 or not l.get("score_was_capped"):
            l["score_total"] = max(0, min(100, round((l.get("score_total") or 0) + d_total)))
    # A photo stamped AFFITTATO / TOO LATE: the flat is gone (2026-10-19,
    # Idealista 34735598 "CASASI TOO LATE!" still listed, graded 8/10).
    if "rented_stamp" in (r.get("red_flags") or []):
        l["is_stale"] = True
        l["gone_checked"] = l.get("gone_checked") or str(r.get("read_at") or "")[:10] or None
    # A grade of grade_max or less is a "contradicts" whatever the verdict
    # says (the rubric's own rule; 5 labelled listings on 2026-10-19 were
    # "doubt" with a grade of 4).
    low_grade = r.get("grade") is not None and r["grade"] <= grade_max
    # Missing information (a room not shown, few photos) is no defect: a
    # verdict resting on that alone never caps (the user, 2026-10-19; 7 of
    # 611 caps). Rubric v3 tells the reader the same.
    flags = set(r.get("red_flags") or [])
    # Sea, a lake or mountains out of the window: the flat isn't in the city
    # it's listed in — out, like a fake (2026-10-31, Immobiliare 133402426:
    # an "attico in Cadore" on Lake Como, read "doubt, low" → 96). Your own
    # verdict on the photos overrides it.
    if "not_in_city" in flags and not r.get("by_user") and not (l.get("_excluded") or l.get("excluded")):
        l.update({"_excluded": True, "_excluded_reason": PHOTO_ELSEWHERE_REASON,
                  "score_total": 0, "hidden_gem": False, "good_value": False})
        return
    info_only = bool(flags) and flags <= {"rooms_not_shown", "few_photos"} and not r.get("by_user")
    # Photos that may be of another flat can't back the deal up, however
    # unsure the reader is (11 "doubt" readings that day, up to 96).
    other = "other_flat" in flags and not r.get("by_user")
    if not info_only and ((r.get("deal_check") == "contradicts" and r.get("confidence") in ("medium", "high"))
                          or low_grade or other):
        l["hidden_gem"] = False
        l["good_value"] = False
        if (l.get("score_total") or 0) > cap:
            l["score_total"] = cap
            l["score_was_capped"] = True
            reason = (f"you judged the photos not convincing → max {cap}" if r.get("by_user")
                      else f"photos graded {r['grade']}/10 → max {cap}" if low_grade and r.get("deal_check") != "contradicts"
                      else f"photos contradict the deal → max {cap}" if r.get("deal_check") == "contradicts"
                      else f"photos may show another flat → max {cap}")
            l["score_cap_reason"] = "; ".join(x for x in (l.get("score_cap_reason"), reason) if x)


# Hidden Gem = a Great Value price and a flat the photos show is lovely
# (2026-10-31, the user: "le hidden gems dovrebbero essere fair pick + great
# value … ci clicco e sono decrepite"). That day 14 of the 35 rental gems had
# photos graded 4.5–6.5 or none read: "cucina e bagni anni '70–'80",
# "cantiere in corso". The price rules pick the candidates (Great Value or
# the old Hidden Gem); the photos decide: 79 rental gems and 5 sale gems
# then, the rest Great Value. Unread photos: Great Value until read.
GEM_PHOTO_MIN = 7
GEM_NOT_TAGS = frozenset({"dated_kitchen", "dated_bathroom", "damp", "cracks", "plan_mismatch",
                          "windowless_bathroom", "dark", "facing_wall", "shabby_building"})


def apply_gem_rule(l: dict) -> None:
    """After the photo verdict: a labelled listing is a Hidden Gem when its
    photos are graded GEM_PHOTO_MIN+, don't contradict the deal and show no
    dated kitchen or bathroom or defect — otherwise a Great Value."""
    if not (l.get("good_value") or l.get("hidden_gem")):
        return
    g = l.get("photo_grade")
    lovely = (isinstance(g, (int, float)) and g >= GEM_PHOTO_MIN and l.get("photo_deal") != "contradicts"
              and not (set(l.get("photo_tags") or []) & GEM_NOT_TAGS))
    l["hidden_gem"], l["good_value"] = lovely, not lovely


def zone_normal_psqm(pool: list, lo: float = 50, hi: float = 90, min_n: int = 8) -> dict:
    """All-in €/m² (ask_psqm_effective) a normal-size flat — lo–hi m² — asks
    in each neighbourhood, live rows only; key "" holds the city median."""
    import statistics
    per_zone, every = {}, []
    for l in pool:
        p, sqm = l.get("ask_psqm_effective"), l.get("sqm") or 0
        if l.get("is_stale") or not p or not lo <= sqm <= hi:
            continue
        every.append(p)
        if l.get("neighbourhood"):
            per_zone.setdefault(l["neighbourhood"], []).append(p)
    ref = {z: statistics.median(v) for z, v in per_zone.items() if len(v) >= min_n}
    if every:
        ref[""] = statistics.median(every)
    return ref


def apply_small_flat_brake(l: dict, ref: dict, max_sqm: float, ratio: float, cap: int) -> None:
    """A small flat priced well above a normal flat in its zone.

    Comps compare a 28 m² flat with other tiny flats, and those always ask
    more per m² (×1.67 under 35 m², ×1.32 at 35–45 m² vs a 50–90 m² flat in
    the same zone), so a dear one read "in line" — 2026-10-24, a 28 m² studio
    at €1,100 all-in scored 78. Judged here against the normal flats of the
    zone instead, so central zones where everything is dear are spared.
    Stamps _small_dear_same_sqm: the m² the same money rents there."""
    l.pop("_small_dear_same_sqm", None)
    sqm, p = l.get("sqm") or 0, l.get("ask_psqm_effective")
    norm = ref.get(l.get("neighbourhood") or "") or ref.get("")
    if not (0 < sqm < max_sqm and p and norm) or p <= norm * ratio:
        return
    l["_small_dear_same_sqm"] = round(p * sqm / norm)
    l["hidden_gem"] = False
    l["good_value"] = False
    if (l.get("score_total") or 0) > cap:
        l["score_total"] = cap
        l["score_was_capped"] = True
        reason = f"small flat dearer than a normal flat here (same money ≈ {l['_small_dear_same_sqm']} m²) → max {cap}"
        l["score_cap_reason"] = "; ".join(x for x in (l.get("score_cap_reason"), reason) if x)


def apply_credible_discount(l: dict, settings: dict) -> None:
    """The price score's part above 50 (a discount) counts as much as the
    photos back the flat: in full from 7/10, three quarters at 6, half at 5,
    a fifth below; credible_unread when the photos aren't read yet; in full
    when the user found them convincing. A price in line with nearby flats
    loses nothing. 2026-10-25: the cheapest listings had the worst interiors
    (over −20 %: 39 % photos ≤5/10, 3 % ≥8; in line: 32 %, 9 %) and filled the
    top while a good flat at a fair price sat 3,108th (id_37058700).
    score_price_raw keeps the uncredited figure."""
    p = l.get("score_price")
    if p is None or p <= 50:
        return
    g = l.get("photo_grade")
    if l.get("photo_by_user") and l.get("photo_deal") == "confirms":
        f = 1.0
    elif not isinstance(g, (int, float)):
        f = settings.get("credible_unread", 0.7)
    else:
        f = 1.0 if g >= 7 else 0.75 if g >= 6 else 0.5 if g >= 5 else 0.2
    if f >= 1:
        return
    new = 50 + (p - 50) * f
    l["score_price_raw"] = p
    l["score_price"] = round(new)
    l["score_total"] = max(0, round((l.get("score_total") or 0) + (new - p) * settings.get("w_price", 0.45)))


def score_all(listings: list, settings: dict | None = None,
              comps_pool: list | None = None) -> list:
    """Score all listings, log null-field coverage, return sorted list.

    Parameters
    ----------
    listings    : the listings to score (written into returned dicts)
    settings    : scoring weights / thresholds; loaded from disk when None
    comps_pool  : pool used for the comps benchmark.  Defaults to *listings*
                  when not supplied, which is the normal single-source case.
                  Pass a larger merged pool (e.g. Idealista + Immobiliare) so
                  every listing has neighbourhood comps available regardless
                  of which source was fetched most recently.
    """
    if settings is None:
        settings = _load_settings()

    pool = comps_pool if comps_pool is not None else listings

    # Listing-page details (condition, heating, energy, condo fees …) from
    # listing_details' cache — applied on every scoring path, see that module.
    if settings.get("use_listing_details", True):
        _seen = {id(l) for l in pool}
        apply_details(pool + [l for l in listings if id(l) not in _seen])

    # Pre-pass: stamp ask_psqm_effective + condo_fee_flag on every listing in
    # the comps pool BEFORE scoring runs, so the comps engine reads one
    # consistent €/m² across the whole pool (rent_condo_basis).
    basis = settings.get("rent_condo_basis", "known")
    if basis == "total":
        zone_med, city_med = zone_condo_psqm(pool)
    for l in pool:
        if basis == "asking":
            l["ask_psqm_effective"] = l.get("ask_psqm") or compute_effective_psqm(l)
        elif basis == "total":
            l["ask_psqm_effective"] = compute_total_psqm(l, zone_med, city_med)
        else:
            l["ask_psqm_effective"] = compute_effective_psqm(l)
        l["condo_fee_flag"]     = get_condo_fee_flag(l)

    # Same flat at another price (relisting, two agencies) groups with its
    # copies, so it is never its own comparable (comps_engine._same_flat).
    comps_index = build_comps_index(pool, relist=settings.get("comps_relist_twins", True))
    stamp_relistings(listings, pool, comps_index)
    stamp_dup_groups(listings, pool, comps_index)
    # Same flat on both sites: each copy gets what the other knows.
    if settings.get("fill_from_twins", True):
        fill_from_twins(pool, comps_index)
    if settings.get("property_impute_unknown"):
        settings = {**settings, "_feature_means": _property_feature_means(pool, settings, comps_index)}
    raw_evals = load_photo_evals() if settings.get("photo_contradicts_cap") else {}
    photo_evals = twin_photo_evals(listings, raw_evals) if raw_evals else {}
    tag_mean = None
    if settings.get("photo_tags_score") and raw_evals:
        pts = [p for p in (photo_tag_points(r, settings.get("photo_tag_max", 15)) for r in raw_evals.values()) if p is not None]
        tag_mean = sum(pts) / len(pts) if pts else None
    small_ref = zone_normal_psqm(pool) if settings.get("small_brake_max_sqm") else {}
    scored = []
    for l in listings:
        s = score_rental(l, pool, settings, comps_index)
        merged = {**l, **s}
        # Same extreme-underpricing flag as sales (rentals at -60 % vs
        # comps are equally suspicious — fake listings exist on both
        # sides of the market).
        apply_extreme_underpricing_flag(merged, merged.get("comps_delta_pct"))
        stamp_text_flags(merged)
        if photo_evals:
            apply_photo_verdict(merged, photo_evals, settings["photo_contradicts_cap"],
                                settings.get("photo_grade_cap_max", 4),
                                settings.get("photo_grade_points", 0), settings.get("w_property", 0.25),
                                tag_mean, settings.get("photo_tag_max", 15))
        if settings.get("credible_discount"):
            apply_credible_discount(merged, settings)
        if small_ref:
            apply_small_flat_brake(merged, small_ref, settings["small_brake_max_sqm"],
                                   settings.get("small_brake_ratio", 1.25),
                                   settings.get("small_brake_cap", 69))
        apply_gem_rule(merged)
        scored.append(merged)

    scored.sort(key=lambda x: x.get("score_total", 0) or 0, reverse=True)

    # Log null-field coverage
    if scored:
        fields_to_check = [
            "omi_loc_mid", "omi_zona", "omi_fascia",
            "floor_n", "elevator", "is_external", "energy_class",
            "has_balcony", "has_parking", "heating_type", "furnished",
            "photo_count", "days_on_market", "bathrooms",
            "metro_nearest_dist_m", "geo_score",
            "comps_median", "comps_confidence",
        ]
        n = len(scored)
        nulls = {
            f: sum(1 for l in scored if l.get(f) is None)
            for f in fields_to_check
        }
        missing = [(f, c) for f, c in sorted(nulls.items(), key=lambda x: -x[1]) if c > 0]
        if missing:
            print(f"  [scoring] null-field coverage ({n} listings):", file=sys.stderr)
            for f, c in missing:
                pct = round(c / n * 100)
                print(f"    {f:<35s} {c:4d}/{n} ({pct:3d}% null)", file=sys.stderr)

    return scored


# ── Convenience re-exports ───────────────────────────────────────────────────

# physical_score kept for backward compatibility
physical_score = property_score


if __name__ == "__main__":
    import json as _json

    # ── LDI table summary ─────────────────────────────────────────────────────
    print(f"LDI table: {len(LDI)} zones loaded")
    above_65 = [(code, v) for code, v in sorted(LDI.items(), key=lambda x: -x[1]) if v >= 65]
    print(f"Hidden-gem eligible zones (LDI≥65): {len(above_65)}")
    for code, v in above_65:
        zone = omi_lookup.ZONES.get(code, {})
        print(f"  {code:5s}  LDI={v:3d}  compr_mid={zone.get('compr_mid')}  {zone.get('descr','')[:50]}")
    e_zones = [c for c in LDI if c.startswith("E")]
    print(f"Suburbana (E-) zones: {e_zones} → LDI {[LDI[c] for c in e_zones]}")
    print(f"Min LDI={min(LDI.values())}  Max LDI={max(LDI.values())}")
    print()

    # ── Badge validation against rentals_latest.json ──────────────────────────
    rent_path = Path(__file__).parent / "dashboard" / "rentals_latest.json"
    if not rent_path.exists():
        print("rentals_latest.json not found — skipping badge validation")
        sys.exit(0)

    raw = _json.loads(rent_path.read_text())
    gems_before = sum(1 for l in raw if l.get("hidden_gem"))
    good_before = sum(1 for l in raw if l.get("good_value"))

    # Rescore with updated criteria (stderr suppressed for cleaner output)
    import io, contextlib
    _buf = io.StringIO()
    with contextlib.redirect_stderr(_buf):
        scored = score_all(raw)

    gems = [l for l in scored if l.get("hidden_gem")]
    good = [l for l in scored if l.get("good_value")]

    def _prop(l):
        return l.get("score_property") or l.get("score_physical") or 0

    # ── Before/after for first 20 listings ───────────────────────────────────
    old_by_id = {l.get("id"): l for l in raw}
    print("Before/after for first 20 listings (sorted by new score desc):")
    print(f"  {'ID':>12}  {'old':>5}  {'new':>5}  {'delta_pct':>9}  {'capped':>6}  "
          f"{'bst_price':>9}  note")
    for l in scored[:20]:
        lid    = l.get("id", "?")
        old_s  = (old_by_id.get(lid) or {}).get("score_total", "–")
        new_s  = l.get("score_total", "–")
        dpct   = l.get("comps_delta_pct")
        capped = "✓" if l.get("score_was_capped") else ""
        bst    = l.get("boosted_price_score", "–")
        note   = ""
        if dpct is not None and dpct > 10:
            note = f"⚠ {dpct:+.1f}%"
        print(f"  {str(lid):>12}  {str(old_s):>5}  {str(new_s):>5}  "
              f"{(f'{dpct:+.1f}%' if dpct is not None else '–'):>9}  "
              f"{capped:>6}  {str(bst):>9}  {note}")
    print()

    # ── Ceiling constraint checks ──────────────────────────────────────────────
    over10  = [l for l in scored
               if (l.get("comps_delta_pct") or 0) > 10
               and (l.get("score_total") or 0) > 62]
    over20  = [l for l in scored
               if (l.get("comps_delta_pct") or 0) > 20
               and (l.get("score_total") or 0) > 50]

    checks = [
        ("No Hidden Gem has score_total < 72",
         [l for l in gems if (l.get("score_total") or 0) < 72]),
        ("No Hidden Gem has property_score < 50",
         [l for l in gems if _prop(l) < 50]),
        ("No Hidden Gem has location_score < 45",
         [l for l in gems if (l.get("score_location") or 0) < 45]),
        ("No Hidden Gem has penalty_score < 70",
         [l for l in gems if (l.get("score_penalty") or 0) < 70]),
        ("No Good Value has score_total < 65",
         [l for l in good if (l.get("score_total") or 0) < 65]),
        ("No Good Value has property_score < 40",
         [l for l in good if _prop(l) < 40]),
        ("No badge on any listing with score_total < 65",
         [l for l in scored if (l.get("hidden_gem") or l.get("good_value"))
          and (l.get("score_total") or 0) < 65]),
        (">10% above comps never scores above 62",  over10),
        (">20% above comps never scores above 50",  over20),
    ]

    print("Validation checks:")
    all_ok = True
    for desc, violations in checks:
        ok = not violations
        print(f"  {'✓' if ok else '✗'} {desc:<52s} (found: {len(violations)} violations)")
        if not ok:
            all_ok = False
            for l in violations[:5]:
                print(f"      id={l.get('id')}  total={l.get('score_total')}  "
                      f"prop={_prop(l)}  loc={l.get('score_location')}  "
                      f"pen={l.get('score_penalty')}  ldi={l.get('ldi_score')}  "
                      f"delta={l.get('comps_delta_pct')}")

    # ── Floor coefficient validation table ───────────────────────────────────
    # floor_score() now returns a single float (the percentage adjustment),
    # not a tuple. Below-ground hard caps live in penalty_score().
    print("Floor coefficient validation:")
    _floor_cases = [
        # (label,              floor_n, elevator, expected_coeff)
        ('Interrato',             -2,   None,    -0.25),
        ('Seminterrato',          -1,   None,    -0.20),
        ('Piano terra',            0,   None,    -0.10),
        ('Piano rialzato',         1,   None,    -0.10),
        ('2° piano, lift',         2,   True,    -0.03),
        ('2° piano, no lift',      2,   False,   -0.15),
        ('3° piano, lift',         3,   True,     0.00),
        ('3° piano, no lift',      3,   False,   -0.20),
        ('5° piano, lift',         5,   True,     0.05),
        ('5° piano, no lift',      5,   False,   -0.25),
        ('8° piano, lift',         8,   True,     0.10),
        ('8° piano, no lift',      8,   False,   -0.30),
        ('Attico (12°), lift',    12,   True,     0.20),
        ('Attico (12°), no lift', 12,   False,   -0.20),
    ]
    _floor_ok = True
    for lbl, fn, elev, exp in _floor_cases:
        _dummy = {'floor_n': fn}
        if elev is not None:
            _dummy['elevator'] = elev
        got = floor_score(_dummy)
        ok = abs(got - exp) < 0.001
        mark = '✓' if ok else '✗'
        if not ok:
            _floor_ok = False
        print(f"  {mark} {lbl:<28} got={got:+.2f}  exp={exp:+.2f}")
    # Below-ground hard-cap assertion (cap lives in score_rental/score_sale_listing)
    _bg_listings = [l for l in scored if (l.get("floor_n") or 0) < 0]
    _bg_above_55 = [l for l in _bg_listings if (l.get("score_total") or 0) > 55]
    if _bg_above_55:
        print(f"  ✗ {len(_bg_above_55)} below-ground listings scored above 55 — cap broken!")
        _floor_ok = False
    else:
        print(f"  ✓ All {len(_bg_listings)} below-ground listings capped at ≤55")
    if not _floor_ok:
        all_ok = False
    print()

    n_capped = sum(1 for l in scored if l.get("score_was_capped"))
    print(f"Hidden Gems:    {len(gems)}  (was: {gems_before} before fix)")
    print(f"Good Value:     {len(good)}  (was: {good_before} before fix)")
    print(f"Ceiling-capped: {n_capped} listings had score reduced by price ceiling")

    if not all_ok:
        sys.exit(1)
