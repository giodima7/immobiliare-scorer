#!/usr/bin/env python3
"""
api.py — Flask backend for the Immobiliare Scorer dashboard.
Replaces serve.py.

Usage:
    python3 api.py
    → http://localhost:8000/

Endpoints:
    GET  /           — dashboard HTML
    GET  /listings   — latest.json
    GET  /status     — {"running": bool}
    POST /fetch      — start a fetch; streams stdout as Server-Sent Events
"""
from __future__ import annotations   # makes X | None annotations lazy — works on Python 3.9

if __name__ == "__main__":
    import memory_guard as _memory_guard
    _memory_guard.malloc_env()          # before anything big is loaded (re-execs once)

import functools
import json as _json
import subprocess
import sys
import threading
import time as _time
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file, stream_with_context

import data_dir

BASE_DIR      = Path(__file__).parent
DASHBOARD_DIR = BASE_DIR / "dashboard"
SCRIPT        = BASE_DIR / "fetch_listings.py"

app = Flask(__name__)

# Return JSON for all HTTP errors so the browser never sees an HTML error page
@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "not found", "path": request.path}), 404

@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({"error": "method not allowed"}), 405

@app.errorhandler(500)
def internal_error(e):
    return jsonify({"error": str(e)}), 500

_fetch_lock    = threading.Lock()
_fetch_running = False

_scanner_lock = threading.Lock()
_scanner_proc = None   # subprocess.Popen for fetch_rentals.py --daemon (primary city)
_idealista_proc = None # subprocess.Popen for fetch_idealista.py --daemon (primary city)
# Every extra-city scanner subprocess spawned by /start-scanner gets its
# Popen handle parked here so /stop-scanner can terminate them too.
# Previously only the integer PIDs were collected and the handles were
# discarded — the extras kept cron-firing every 60 min as orphans even
# after the user clicked Stop or restarted api.py.
_scanner_extras: list = []

# Daemon watchdog (2026-11-21). The Immobiliare daemon was killed when the
# Mac ran out of memory on 2026-11-16 and stayed down for 4.5 days: the
# status said "running" because the Idealista daemon still was, and nothing
# started it again. While the scanner is meant to run (Start, until Stop),
# _daemon_watchdog restarts a daemon that died — after 1, 2, 4… minutes,
# at most WATCHDOG_MAX_RESTARTS a day — and /scanner-status says it's down.
_scanner_wanted = False
_scanner_body: dict = {}
_scanner_city = "milano"
WATCHDOG_MAX_RESTARTS = 6
_watchdog: dict = {s: {"down_since": None, "exit_code": None, "restarts": []}
                   for s in ("immobiliare", "idealista")}


def _sweep_orphan_scanner_pids() -> list[int]:
    """
    Find and SIGTERM every `fetch_rentals.py --daemon` /
    `fetch_idealista.py --daemon` / `fetch_listings.py` process
    currently running for this checkout — excluding our own
    in-process subprocesses (the Popen handles we already track).

    Runs at api.py startup (to reap ghosts from a previous session)
    AND inside /stop-scanner as a backstop. Returns the list of PIDs
    we actually killed so the response can report them.

    Match strategy: scan `ps -eo pid,command` for fetch_*.py whose
    command line contains our BASE_DIR — that way we don't accidentally
    kill another project's scanner sharing the same script name.
    """
    import subprocess as _sp
    import os as _os
    base = str(BASE_DIR)
    me   = _os.getpid()
    known_pids = set()
    for p in (_scanner_proc, _idealista_proc, *_scanner_extras):
        if p is not None:
            try: known_pids.add(p.pid)
            except Exception: pass
    killed: list[int] = []
    try:
        out = _sp.check_output(["ps", "-eo", "pid,command"], text=True)
    except Exception as exc:
        print(f"[orphan-sweep] ps failed: {exc}")
        return killed
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pid_s, _, cmd = line.partition(" ")
            pid = int(pid_s)
        except ValueError:
            continue
        if pid == me or pid in known_pids:
            continue
        if base not in cmd:
            continue
        if not any(tag in cmd for tag in
                   ("fetch_rentals.py", "fetch_idealista.py", "fetch_listings.py")):
            continue
        # Only ghost the daemonised ones — one-shot fetches that happen
        # to be in flight from the current /start-scanner extras are
        # tracked in _scanner_extras and excluded above.
        try:
            _os.kill(pid, 15)  # SIGTERM
            killed.append(pid)
            print(f"[orphan-sweep] killed {pid}: {cmd[:120]}")
        except Exception as exc:
            print(f"[orphan-sweep] kill {pid} failed: {exc}")
    return killed

# ── Background geo enrichment ─────────────────────────────────────────────────
# Legacy single-status dicts: kept so the existing dashboard polling code that
# reads st.geo_enrich / st.geo_sale_enrich keeps working unchanged. Mirrors
# the milano slot of _geo_jobs.
_geo_status: dict = {"running": False, "done": 0, "total": 0, "error": None}
_geo_stop   = threading.Event()

# ── Background geo enrichment — sales ────────────────────────────────────────
_geo_sale_status: dict = {"running": False, "done": 0, "total": 0, "error": None}
_geo_sale_stop   = threading.Event()

# ── Multi-city enrichment queue ──────────────────────────────────────────────
# Per-(city, type) progress, keyed "{city}:{rental|sale}". The orchestrator
# below drains _geo_queue one entry at a time, mutating the matching slot.
# The dashboard polls scanner-status and renders each row.
_geo_jobs: dict[str, dict] = {}
_geo_queue: list[tuple[str, str]] = []
_geo_queue_lock = threading.Lock()
_geo_queue_stop = threading.Event()       # global cancel for the orchestrator
_geo_orchestrator_thread: threading.Thread | None = None

def _geo_stop_requested(own_stop: threading.Event) -> bool:
    """True when the user pressed Stop — either the worker's own flag or
    the queue-wide one. Workers clear their own flag on start, so a Stop
    that lands between queue jobs (POI download, pending preview) is only
    visible through _geo_queue_stop."""
    return own_stop.is_set() or _geo_queue_stop.is_set()

def _clear_stale_queue_stop() -> None:
    """_geo_queue_stop stays set after a Stop until the next queue run.
    Standalone starts (POST /geo-enrich, /geo-enrich-sales) clear it when
    no queue is alive, otherwise the new worker would stop immediately."""
    if not (_geo_orchestrator_thread and _geo_orchestrator_thread.is_alive()):
        _geo_queue_stop.clear()

def _geo_job_key(city: str, kind: str) -> str:
    return f"{city}:{kind}"

def _geo_job_init(city: str, kind: str, state: str = "queued") -> dict:
    """Create/replace a progress slot for one (city, kind) job."""
    slot = {
        "city": city, "kind": kind, "state": state,
        "running": False, "done": 0, "total": 0, "error": None,
        "phase": None,       # human-readable: "polygon"/"geocoding"/"rescoring"/"pushing"
        "phase_label": None, # localised label for the dashboard
        "started_at": None, "finished_at": None,
    }
    _geo_jobs[_geo_job_key(city, kind)] = slot
    return slot


def _geo_set_phase(slot: dict, phase: str, label: str | None = None) -> None:
    """Mark which sub-step of enrichment the worker is in. Picked up by
    the dashboard so the user can see WHAT is happening, not just IF.

    No-op once DELETE /geo-enrich has marked the slot "stopping" — the
    worker may still be finishing a step, and flipping the label back to
    "Rescoring…" makes the Stop button look ignored."""
    if slot.get("phase") == "stopping":
        return
    slot["phase"]       = phase
    slot["phase_label"] = label or {
        "polygon":   "Applying OMI zones",
        "geocoding": "Geocoding + enriching listings",
        "rescoring": "Rescoring city listings",
        "pushing":   "Syncing to Supabase",
    }.get(phase, phase)

def _geo_job(city: str, kind: str) -> dict:
    """Fetch an existing slot, creating an empty one if missing."""
    key = _geo_job_key(city, kind)
    if key not in _geo_jobs:
        _geo_job_init(city, kind, state="idle")
    return _geo_jobs[key]

_RE_POSIZIONE_APPROSSIMATIVA = None  # lazy-compiled

def _has_geocodable_data(l: dict) -> bool:
    """
    Single source of truth for "could enrich_geo.enrich() resolve coordinates
    for this listing?". Used by both per-city workers AND _count_pending_for
    so the preview number on the dashboard matches the actual job size.

    Four routes (checked in priority order):
      1. Stored coordinates                    → fastest path, always works
      2. Non-placeholder address string        → Photon / Nominatim geocoding
      3. Title embeds "in [Location]" or
         "a [UppercaseLocation]" (Idealista)   → enrich() extracts & geocodes
      4. Non-empty neighbourhood name          → neighbourhood-centroid fallback
    """
    global _RE_POSIZIONE_APPROSSIMATIVA
    import re as _re
    if _RE_POSIZIONE_APPROSSIMATIVA is None:
        _RE_POSIZIONE_APPROSSIMATIVA = _re.compile(r'posizione approssimativa', _re.I)

    if l.get("latitude") and l.get("longitude"):
        return True
    if l.get("source") in ("subito", "casait"):
        return False   # fetch_subito / fetch_casait already read its text for a place, or found none
    addr = (l.get("address") or "").strip()
    if addr and not _RE_POSIZIONE_APPROSSIMATIVA.search(addr):
        return True
    title = (l.get("title") or "").strip()
    if title and (_re.search(r'\s+in\s+', title, _re.I)
                  or _re.search(r'\s+a\s+(?=[A-ZÀ-ɏ])', title)):
        return True
    nbhd = (l.get("neighbourhood") or "").strip()
    if (nbhd
            and nbhd.lower() not in {"—", "-", ""}
            and not _RE_POSIZIONE_APPROSSIMATIVA.search(nbhd)):
        return True
    return False


def _geo_contaminated(entry: dict | None) -> bool:
    """A nearest-metro distance > 50 km is always wrong: every supported
    city fits inside a 50 km radius. Catches the pre-fix Roma/Napoli/
    La-Maddalena rows matched against Milan POIs (~600 km away)."""
    md = entry.get("metro_nearest_dist_m") if entry else None
    return md is not None and md > 50_000


def _geo_is_current(entry: dict | None, pois_version: str | None) -> bool:
    """True when a listing (or its cache entry) already carries usable geo
    data computed from the city's current POI file. A re-downloaded POI
    file changes the version, so every listing gets recomputed once —
    locally, no network for listings that have coordinates.

    Single predicate for both workers AND _count_pending_for, so the
    preview number matches the job the worker actually runs."""
    if not entry or entry.get("geo_score") is None or _geo_contaminated(entry):
        return False
    return not pois_version or entry.get("geo_pois_version") == pois_version


# A listing enrichment couldn't place (no coordinates, an address no
# geocoder knows — "Bande Nere - Gambara, Milano") stayed pending for ever:
# with a dashboard open the auto-enrichment retried it every ~70 s, each
# time rescoring the whole city (~20 s) and pushing (2026-10-18: 61 runs
# for the same 4 Idealista rows in an hour). The failed attempt is cached
# and the row waits GEO_RETRY_DAYS — or until what it's placed by changes.
GEO_RETRY_DAYS = 7


def _geo_input_key(l: dict) -> str:
    """What enrich() places a listing by: coordinates, address,
    neighbourhood, title (enrich_geo.enrich, priorities 1–4)."""
    import hashlib
    raw = "|".join(str(l.get(k) or "") for k in ("latitude", "longitude", "address", "neighbourhood", "title"))
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def _geo_unplaced(geo: dict) -> bool:
    return geo.get("geo_score") is None and geo.get("omi_source") == "no_coordinates"


def _geo_failed_entry(l: dict) -> dict:
    """The cache entry for a listing enrichment couldn't place."""
    return {"geo_failed_at": round(_time.time()), "geo_failed_for": _geo_input_key(l)}


def _geo_recently_failed(l: dict, cached: dict | None) -> bool:
    at = (cached or {}).get("geo_failed_at")
    return bool(at and cached.get("geo_failed_for") == _geo_input_key(l)
                and _time.time() - float(at) < GEO_RETRY_DAYS * 86400)


def _geo_needs_enrich(l: dict, cached: dict | None, pois_version: str | None) -> bool:
    if _geo_is_current(l, pois_version):
        return False
    if _geo_recently_failed(l, cached):
        return False
    return not (_geo_is_current(cached, pois_version) and not _geo_contaminated(l))


def _resolve_city_path(city: str, kind: str) -> Path:
    """
    Resolve the JSON path for a (city, kind) pair: data.noindex/<city>_…
    (data_dir.listings_path), falling back to the legacy un-prefixed
    dashboard/ file for Milan when the per-city file hasn't been written
    yet. Returns the per-city path either way — callers that need to
    create the file use this as the write target.
    """
    p = data_dir.listings_path(city, kind)
    if p.exists() or city != "milano":
        return p
    legacy = DASHBOARD_DIR / ("rentals_latest.json" if kind == "rental" else "sales_latest.json")
    return legacy if legacy.exists() else p


# ── Pending-count preview ────────────────────────────────────────────────────
# Used by the Settings → Data Enrichment panel so the user knows how much
# work each (city, kind) job will do BEFORE clicking Run-all. Computing it
# means opening every file + walking the enrichment cache, which is too
# heavy to do per poll — cache the result with a short TTL and only
# recompute when the file mtime changes or the TTL expires.
_GEO_PENDING_CACHE: dict[str, dict] = {}   # key: "{city}:{kind}" → {count, total, mtime, computed_at}
_GEO_PENDING_TTL = 60.0  # seconds
# /scanner-status (_all_pending): at most this often, even when the file
# changed. The rentals file is rewritten many times an hour while the
# daemons catch up, and each recount parses it (120 MB) plus the enrichment
# cache (55 MB): one cold count peaks at ~1.7 GB (2026-11-21). The workers
# still invalidate the counts when they finish, and the geo queue's own
# check (poll=False) keeps the short rule.
_GEO_PENDING_POLL_SEC = 300.0


def _single_flight(fn):
    """While one thread computes fn(), the others get its last value instead
    of computing it again in parallel (or wait for the very first one).
    Each dashboard tab polls /scanner-status every 10 s; on 2026-11-21 the
    polls overlapped while the API was busy, and every one of them parsed
    the same 100+ MB files at once (4 concurrent: 4.3–4.7 GB peak)."""
    lock = threading.Lock()
    last: dict = {}

    @functools.wraps(fn)
    def wrapper():
        had_value = "value" in last
        if not lock.acquire(blocking=not had_value):
            return last["value"]                   # another thread is computing
        try:
            if had_value or "value" not in last:   # else the first call finished while we waited
                last["value"] = fn()
        finally:
            lock.release()
        return last["value"]
    return wrapper


def _count_pending_for(city: str, kind: str, poll: bool = False) -> dict:
    """
    Return {"count": N pending, "total": N listings, "stale": bool}.
    `count` mirrors what the worker would actually process; `stale`
    flags whether the file is missing entirely.
    """
    key  = _geo_job_key(city, kind)
    path = _resolve_city_path(city, kind)
    if not path.exists():
        return {"count": 0, "total": 0, "stale": True}

    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {"count": 0, "total": 0, "stale": True}

    cached = _GEO_PENDING_CACHE.get(key)
    now    = _time.time()
    age    = now - (cached or {}).get("computed_at", 0)
    if cached and ((cached.get("mtime") == mtime and age < _GEO_PENDING_TTL)
                   or (poll and age < _GEO_PENDING_POLL_SEC)):
        return {"count": cached["count"], "total": cached["total"], "stale": False}

    try:
        import enrichment_cache as _ecache
        _ecache.load()
        data = _json.loads(path.read_text())
    except Exception:
        return {"count": 0, "total": 0, "stale": True}

    # Cache key source. Sales always use "sale"; rentals derive per listing
    # (immobiliare vs idealista) so they hit the right cache entry.
    src_key = "sale" if kind == "sale" else None
    try:
        from enrich_geo import current_pois_version
        pois_version = current_pois_version(city)
    except Exception:
        pois_version = None
    pending = 0
    for l in data:
        lid = l.get("id")
        if not lid:
            continue
        src = src_key or l.get("source") or "immobiliare"
        # Same predicates as both workers — guarantees the preview number
        # matches the actual job size.
        if _geo_needs_enrich(l, _ecache.get(src, lid), pois_version) and _has_geocodable_data(l):
            pending += 1

    _GEO_PENDING_CACHE[key] = {
        "count": pending, "total": len(data),
        "mtime": mtime, "computed_at": now,
    }
    return {"count": pending, "total": len(data), "stale": False}


@_single_flight
def _all_pending() -> dict:
    """Per-(city, kind) pending counts for the four active cities."""
    out = {}
    for city in ("milano", "roma", "napoli", "la_maddalena"):
        for kind in ("rental", "sale"):
            out[_geo_job_key(city, kind)] = _count_pending_for(city, kind, poll=True)
    return out


def _invalidate_pending_cache(city: str | None = None, kind: str | None = None) -> None:
    """Drop pending-count cache entries so the next poll recomputes."""
    if city is None and kind is None:
        _GEO_PENDING_CACHE.clear()
        return
    if city and kind:
        _GEO_PENDING_CACHE.pop(_geo_job_key(city, kind), None)
        return
    if city:
        for k in list(_GEO_PENDING_CACHE):
            if k.startswith(f"{city}:"):
                _GEO_PENDING_CACHE.pop(k, None)

# ── Sales fetch (fetch_listings.py) ──────────────────────────────────────────
_sale_fetch_lock   = threading.Lock()
_sale_proc: subprocess.Popen | None = None
_sale_fetch_status: dict = {"running": False, "last_run": None, "count": 0, "error": None}

# ── Idealista sale fetch (fetch_idealista.py --mode sale) ─────────────────────
_ideal_sale_proc: subprocess.Popen | None = None
_ideal_sale_lock   = threading.Lock()
_ideal_sale_status: dict = {"running": False, "last_run": None, "count": 0, "error": None}

# ── Data-quality cache ────────────────────────────────────────────────────────
_dq_cache: dict | None = None
_dq_cache_ts: float = 0.0
_DQ_SALE_CACHE: dict | None = None
_dq_sale_cache_ts: float = 0.0
_DQ_CACHE_TTL = 60.0  # seconds


def _omi_norm(v):
    """Values dashboard_io.slim_listing drops on write read back as None."""
    return None if v in (None, "", [], {}) else v


def _apply_omi_polygon(data: list, ecache=None, city: str | None = None) -> int:
    """
    Apply omi_lookup.lookup_for_city() to every listing that has coordinates
    but no OMI data from its own city.

    Each listing is matched against its city's polygons (its `city` field,
    else `city`, else Milan). A listing whose stored zone/price isn't in its
    city's zone table is re-matched too: the old Milan-only lookup gave some
    Roma/Napoli rows Milan zones (nearest-centroid fallback, ~600 km away),
    and the "already has omi_loc_mid" skip kept them wrong forever.

    Runs in-memory (no network calls) — typically completes in < 1 s for 1 000+
    listings.  Updates the listing dicts in-place and, if an ecache module is
    supplied, also updates the cached enrichment entry so the data persists.

    Returns the number of listings updated.
    """
    try:
        import omi_lookup as _omi
    except Exception as exc:
        print(f"  [omi] omi_lookup unavailable: {exc}", file=sys.stderr)
        return 0

    zone_tables: dict = {}
    def _zones_for(c: str):
        if c not in zone_tables:
            try:
                zone_tables[c] = _omi.load_city_zones(c)
            except Exception as exc:
                print(f"  [omi] no OMI data for {c}: {exc}", file=sys.stderr)
                zone_tables[c] = None
        return zone_tables[c]

    updated = 0
    cache_updates: list = []
    for l in data:
        l_city = (l.get("city") or city or "milano").strip().lower().replace(" ", "_")
        zones = _zones_for(l_city)
        if zones is None:
            continue
        stored = l.get("omi_loc_mid")
        if stored is not None:
            z = zones.get(l.get("omi_zona"))
            # fascia too: the sales scraper's legacy scorer (fetch_listings
            # score_listing) writes its own neighbourhood-table fascia over
            # the polygon zone's — 82 % of Milan sales carried e.g. zone D34
            # with fascia B, feeding the wrong fascia-fallback comps pool.
            if (z is not None and z.get("loc_mid") == stored
                    and z.get("fascia") == l.get("omi_fascia")):
                continue   # already polygon-matched against its own city
        lat = l.get("latitude") or l.get("lat")
        lng = l.get("longitude") or l.get("lng")
        if not lat or not lng:
            continue
        try:
            zone, src = _omi.lookup_for_city(float(lat), float(lng), city=l_city)
        except Exception:
            continue
        if not zone:
            continue

        omi_fields = {
            "omi_zona":      zone["zona"],
            "omi_fascia":    zone["fascia"],
            "omi_descr":     zone["descr"],
            "omi_loc_min":   zone["loc_min"],
            "omi_loc_max":   zone["loc_max"],
            "omi_loc_mid":   zone["loc_mid"],
            "omi_compr_min": zone["compr_min"],
            "omi_compr_max": zone["compr_max"],
            "omi_compr_mid": zone["compr_mid"],
            "omi_source":    src,
        }
        # Zones without OMI prices (e.g. Milan R2) yield None/"" fields,
        # which slim_listing strips on write — so the listing comes back
        # without them and would count as "updated" on every run, forcing
        # a pointless full-city rescore. Only count real changes.
        if all(_omi_norm(l.get(k)) == _omi_norm(v) for k, v in omi_fields.items()):
            continue
        l.update(omi_fields)
        updated += 1
        cache_updates.append((l.get("source", "immobiliare"), l["id"], omi_fields))

    # Persist all cache updates in a single bulk write (avoids 1 000+ individual flushes)
    if ecache is not None and cache_updates:
        try:
            merged_updates = []
            for src_key, lid, fields in cache_updates:
                existing = ecache.get(src_key, lid) or {}
                merged_updates.append((src_key, lid, {**existing, **fields}))
            ecache.bulk_save(merged_updates)
        except Exception as exc:
            print(f"  [omi] cache bulk_save failed: {exc}", file=sys.stderr)

    if updated:
        print(f"  [omi] polygon fields applied to {updated} listings", file=sys.stderr)
    return updated


def _geo_enrich_worker(city: str = "milano"):
    """
    Background thread: enrich all rental listings for `city` that aren't
    yet in the enrichment cache.

    Strategy:
      • OMI polygon lookup + haversine POI distances: in-memory, parallel (fast)
      • OSRM walk times: one table API call per metro station per 500-listing chunk
      • Flush to disk after every chunk so the dashboard updates in real time

    Progress is written to BOTH the per-city slot (`_geo_jobs[city:rental]`)
    AND, for Milan, the legacy `_geo_status` dict so the existing
    stats-bar progress UI keeps working without code changes.
    """
    global _geo_status
    _geo_stop.clear()
    slot = _geo_job_init(city, "rental", state="running")
    slot.update({"running": True, "started_at": _time.time()})
    if city == "milano":
        _geo_status = {"running": True, "done": 0, "total": 0, "error": None}

    def _mark_progress(done: int, total: int) -> None:
        """Single point of truth so per-city slot + legacy dict stay in sync."""
        slot["done"]  = done
        slot["total"] = total
        if city == "milano":
            _geo_status["done"]  = done
            _geo_status["total"] = total
    try:
        import enrichment_cache as _ecache
        import scoring as _scoring

        rent_path = _resolve_city_path(city, "rental")
        if not rent_path.exists():
            # Scanner hasn't run on this machine yet — pull the current
            # rows from Supabase so the user can still re-enrich without
            # waiting for the next scan.
            _load_env()
            from supabase_sync import hydrate_local_json
            if not hydrate_local_json(rent_path, "rental"):
                err = (
                    f"{rent_path.name} not found — set SUPABASE_URL / "
                    f"SUPABASE_SERVICE_KEY in .env, or run a scan first"
                )
                slot["error"] = err
                if city == "milano":
                    _geo_status["error"] = err
                return

        data = _json.loads(rent_path.read_text())
        _ecache.load()   # warm up in-memory cache

        # ── Pass 0: pins far from their neighbourhood (geo_index.repin_far) ──
        # Re-placed and their cached geo dropped, so the passes below
        # recompute OMI and POI distances from the new pin.
        import geo_index as _gi
        _repinned = _gi.repin_far(data)
        if _repinned:
            _ecache.delete(_repinned)
            print(f"  [geo][{city}] {len(_repinned)} pins far from their neighbourhood re-placed", flush=True)

        # ── Pass 1: fast in-memory OMI polygon application ───────────────────
        # Fixes all listings that have coordinates but were cached before
        # omi_lookup existed (no Overpass call needed).
        _geo_set_phase(slot, "polygon")
        n_omi = _apply_omi_polygon(data, _ecache, city=city)
        # Stop before the full-city rescore, not after: it takes minutes on
        # Milan and can't be interrupted. The OMI fields applied in memory
        # are cheap to redo on the next run.
        if _geo_stop_requested(_geo_stop):
            print(f"  [geo][{city}] stopped by request")
            return
        if n_omi > 0:
            _geo_set_phase(slot, "rescoring", "Rescoring after OMI pass")
            _flush_geo(data, rent_path, _scoring)

        # ── Pass 2: Overpass POI enrichment for uncached listings ─────────────
        # Skip only if the cache entry already contains Overpass data (geo_score).
        # A cache entry with only OMI polygon fields (no geo_score) still needs
        # Overpass enrichment — this happens when the scan's inline enrich_batch
        # timed out but the OMI polygon pass ran and partially populated the cache.
        from enrich_geo import current_pois_version
        pois_version = current_pois_version(city)

        def _needs_overpass(l):
            cached = _ecache.get(l.get("source", "immobiliare"), l["id"])
            return _geo_needs_enrich(l, cached, pois_version)

        # _has_geocodable_data is the module-level helper — same predicate
        # the dashboard's preview count uses, so the worker's processed
        # total matches what the UI promised.
        need_idx = [
            i for i, l in enumerate(data)
            if _needs_overpass(l) and _has_geocodable_data(l)
        ]
        n_needs_geocoding = sum(
            1 for i in need_idx
            if not (data[i].get("latitude") and data[i].get("longitude"))
        )
        _mark_progress(n_omi, len(need_idx) + n_omi)   # polygon pass already counted
        if need_idx:
            _geo_set_phase(slot, "geocoding")
        print(f"  [geo][{city}] background enrichment: {len(need_idx)} listings to process "
              f"({n_needs_geocoding} need Nominatim geocoding)")

        from enrich_geo import enrich_batch as _enrich_batch

        WORKERS    = 8
        # Chunk size trades off progress-bar granularity vs. I/O overhead.
        # When geocoding is needed (Photon: ~3 req/sec) a 500-listing chunk
        # takes ~2-3 minutes before the counter updates — looks frozen.
        # Use small chunks (24) so the counter ticks every ~8 seconds.
        # When all listings already have coordinates, use large chunks (500)
        # since the work is pure in-memory and each chunk completes in < 1 s.
        CHUNK_SIZE      = 24 if n_needs_geocoding > 50 else 500
        MAX_NULL_STREAK = 10   # stop if a whole chunk returns no geo data
        done_count      = 0
        placed_count    = 0     # rows that got geo data (a run placing none changes nothing)
        null_streak     = 0

        # Chunks: all OMI polygon lookups and haversine POI distances run
        # in parallel (pure in-memory).  No OSRM table calls are made —
        # the public server only exposes foot-profile routing,
        # not the table service, so walk times are haversine-derived.
        for chunk_start in range(0, len(need_idx), CHUNK_SIZE):
            if _geo_stop_requested(_geo_stop):
                print(f"  [geo][{city}] stopped by request")
                break
            if null_streak >= MAX_NULL_STREAK:
                remaining = len(need_idx) - chunk_start
                print(f"  [geo] {null_streak} consecutive nulls — skipping remaining {remaining}")
                break

            chunk_idxs     = need_idx[chunk_start:chunk_start + CHUNK_SIZE]
            chunk_listings = [data[i] for i in chunk_idxs]

            geo_results = _enrich_batch(chunk_listings, max_workers=WORKERS)

            cache_entries = []
            chunk_nulls   = 0
            chunk_placed  = 0
            for idx, geo in zip(chunk_idxs, geo_results):
                src = data[idx].get("source", "immobiliare")
                if _geo_unplaced(geo):
                    # Remember the attempt, not the nulls (see GEO_RETRY_DAYS).
                    cache_entries.append((src, data[idx]["id"], _geo_failed_entry(data[idx])))
                    chunk_nulls += 1
                    continue
                data[idx].update(geo)
                cache_entries.append((src, data[idx]["id"], geo))
                chunk_placed += 1
                if geo.get("geo_score") is None:
                    chunk_nulls += 1

            _ecache.bulk_save(cache_entries)
            done_count   += len(chunk_idxs)
            placed_count += chunk_placed
            null_streak  = null_streak + chunk_nulls if chunk_nulls == len(chunk_idxs) else 0
            _mark_progress(n_omi + done_count, slot["total"])

            # Flush after every chunk so the dashboard reflects progress in real time.
            # Cross-process flock + merge-by-id: protects against the
            # scanner-vs-enrich race AND the scanner-vs-scanner race.
            if chunk_placed:
                _atomic_merge_write(data, rent_path)
            print(f"  [geo][{city}] {done_count}/{len(need_idx)} done")

        # Stopped mid-run: skip the final rescore + push. Enriched chunks are
        # already in the JSON and the cache; their scores catch up on the
        # next rescore.
        if _geo_stop_requested(_geo_stop):
            return

        # Final flush — mark total complete so UI shows 100 %.
        _mark_progress(slot["total"], slot["total"])
        # Skip the rescore + supabase push when nothing actually changed
        # (n_omi was 0 AND the chunks placed nothing). Otherwise we spend
        # minutes rescoring a city whose data is byte-identical to disk.
        if n_omi == 0 and placed_count == 0:
            print(f"  [geo][{city}] nothing placed ({done_count} tried) — skipping rescore")
            return
        # The OMI pass already rescored + flushed; only rescore again if
        # the chunk loop added geo data on top of it.
        if placed_count > 0:
            _geo_set_phase(slot, "rescoring")
            _flush_geo(data, rent_path, _scoring)
        # Push the enriched rows back to Supabase so the deployed
        # dashboard sees the new geo fields without waiting for the
        # next scan. Quiet failure if creds aren't set — the local
        # JSON is already updated.
        _geo_set_phase(slot, "pushing")
        try:
            from supabase_sync import push_local_json
            push_local_json(rent_path, "rental")
        except Exception as exc:
            print(f"  [geo][{city}] supabase push after enrich failed: {exc}")
        print(f"  [geo][{city}] enrichment complete: {n_omi + done_count} done")

    except Exception as exc:
        slot["error"] = str(exc)
        if city == "milano":
            _geo_status["error"] = str(exc)
        print(f"  [geo][{city}] worker crashed: {exc}")
    finally:
        slot["running"] = False
        # A user-triggered stop wins over "done" so the row reads "Stopped"
        # in the dashboard even though we still exit cleanly. The legacy
        # _geo_status uses error for the same signal (kept for back-compat).
        if slot.get("error"):
            slot["state"] = "error"
        elif _geo_stop_requested(_geo_stop):
            slot["state"] = "stopped"
        else:
            slot["state"] = "done"
        slot["phase"]       = None
        slot["phase_label"] = None
        slot["finished_at"] = _time.time()
        if city == "milano":
            _geo_status["running"] = False
        # File on disk just changed (rescored + flushed) → pending count
        # is now stale. Drop the cache so the next poll recomputes from
        # the fresh file.
        _invalidate_pending_cache(city, "rental")


def _merge_by_id_with_disk(in_memory: list, path: Path) -> list:
    """Combine our in-memory list with whatever's currently on disk.

    The geo-enrich worker holds its `data` array for the entire
    enrichment pass (often 10+ minutes). During that window the
    scanner subprocess may write fresh listings to the same file.
    Without re-reading at flush time we'd wipe those writes — the
    bug that ate every "new" Immobiliare row on 2026-05-25.

    Strategy: for every ID present in our in-memory copy, our enriched
    version wins (we have geo/OMI/score updates the disk doesn't).
    For IDs only on disk (added by another writer mid-pass), preserve
    them verbatim. Preserves the disk ordering for stability; appends
    our memory-only rows at the end (rare path — happens only when
    a row was loaded by us but later deleted by another writer).
    """
    try:
        disk = _json.loads(path.read_text())
    except Exception:
        # File missing / corrupted — fall back to our in-memory only.
        return list(in_memory)
    by_id = {str(l.get("id")): l for l in in_memory if l.get("id") is not None}
    merged: list = []
    seen: set = set()
    for l in disk:
        lid = str(l.get("id"))
        if lid in by_id:
            merged.append(by_id[lid])
            seen.add(lid)
        else:
            merged.append(l)
    for lid, l in by_id.items():
        if lid not in seen:
            merged.append(l)
    return merged


def _atomic_merge_write(in_memory: list, path: Path,
                        finalize=None) -> list:
    """Merge `in_memory` with the on-disk file and write the result, all
    under the same flock the scanners use. Returns the merged list (post-
    finalize) so the caller can use it for downstream operations.

    `finalize(merged)` is an optional callback that runs AFTER the merge
    and BEFORE the write — used to apply rescoring / explain / cleanup
    before persisting. Defaults to a no-op pass-through.

    Cross-process safety: acquires the SAME .lock file fetch_rentals's
    write_output uses, so a scanner can't sneak a write in between our
    re-read and our write. Without this lock, the bug that ate every
    new Immobiliare listing on 2026-05-25 would re-emerge any time the
    enrich worker and a scanner finished a chunk in the same second.
    """
    import fcntl
    from dashboard_io import write_snapshot as _ws
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        merged = _merge_by_id_with_disk(in_memory, path)
        if finalize is not None:
            merged = finalize(merged)
        clean = [{k: v for k, v in l.items() if k != "omi"} for l in merged]
        tmp = path.with_suffix(".tmp")
        _ws(tmp, clean)
        tmp.replace(path)
        return merged
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fh.close()


def _flush_geo(data: list, path: Path, scoring_mod):
    """Rescore and write JSON atomically — race-safe across processes.

    Uses _atomic_merge_write so the read-merge-rescore-write block runs
    under the same flock the scanners use. score_all + explain_all run
    inside the finalize callback, so the rescored result is what gets
    persisted.
    """
    global _dq_cache
    _dq_cache = None  # invalidate data-quality cache after new data is written

    def _finalize(merged):
        scored = scoring_mod.score_all(list(merged))
        # Refresh score_reasons too — without this the bullets stay
        # anchored to the previous scan's scores and can contradict
        # the new ones (e.g. "Quieter / less-connected pocket" on a
        # listing whose location score just got recomputed to 80+
        # after geo enrichment landed).
        from explain import explain_all
        explain_all(scored)
        return scored

    _atomic_merge_write(data, path, finalize=_finalize)


def _flush_sale_geo(data: list, path: Path):
    """Rescore sales and write JSON atomically — race-safe across processes."""
    global _DQ_SALE_CACHE
    _DQ_SALE_CACHE = None  # invalidate sales DQ cache
    from scoring import score_all_sales
    from explain import explain_all_sales

    def _finalize(merged):
        scored = score_all_sales(list(merged))
        explain_all_sales(scored)
        return scored

    _atomic_merge_write(data, path, finalize=_finalize)


def _geo_enrich_sales_worker(city: str = "milano"):
    """
    Background thread: enrich sale listings for `city` that aren't yet in
    the enrichment cache. Cache keys use the `sale` source prefix.

    Progress is written to BOTH `_geo_jobs[city:sale]` AND the legacy
    `_geo_sale_status` dict (Milan-only mirror) so the stats-bar progress
    UI keeps working without changes.
    """
    global _geo_sale_status
    _geo_sale_stop.clear()
    slot = _geo_job_init(city, "sale", state="running")
    slot.update({"running": True, "started_at": _time.time()})
    if city == "milano":
        _geo_sale_status = {"running": True, "done": 0, "total": 0, "error": None}

    def _mark_progress(done: int, total: int) -> None:
        slot["done"]  = done
        slot["total"] = total
        if city == "milano":
            _geo_sale_status["done"]  = done
            _geo_sale_status["total"] = total
    try:
        import enrichment_cache as _ecache

        sale_path = _resolve_city_path(city, "sale")
        if not sale_path.exists():
            _load_env()
            from supabase_sync import hydrate_local_json
            if not hydrate_local_json(sale_path, "sale"):
                err = (
                    f"{sale_path.name} not found — set SUPABASE_URL / "
                    f"SUPABASE_SERVICE_KEY in .env, or run a scan first"
                )
                slot["error"] = err
                if city == "milano":
                    _geo_sale_status["error"] = err
                return

        data = _json.loads(sale_path.read_text())
        _ecache.load()

        # Fast OMI polygon pass
        n_omi = _apply_omi_polygon(data, _ecache, city=city)

        # Backfill from cache: apply any cached geo fields that aren't yet in the
        # file (e.g. from a previous enrichment run whose flush was incomplete).
        GEO_FIELDS = ("geo_score", "metro_nearest_dist_m", "metro_nearest_name",
                      "pois", "walk_score", "park_nearest_dist_m",
                      "supermarket_nearest_dist_m", "geo_pois_version")
        n_backfill = 0
        for l in data:
            if l.get("geo_score") is not None:
                continue
            cached = _ecache.get(l.get("source", "sale"), l["id"])
            if cached and cached.get("geo_score") is not None:
                for f in GEO_FIELDS:
                    if f in cached:
                        l[f] = cached[f]
                n_backfill += 1

        # Same as the rental worker: bail before the full rescore, not after.
        if _geo_stop_requested(_geo_sale_stop):
            print(f"  [geo-sale][{city}] stopped by request")
            return
        if n_omi > 0 or n_backfill > 0:
            print(f"  [geo-sale][{city}] backfill: {n_backfill} from cache, {n_omi} OMI polygon")
            _geo_set_phase(slot, "rescoring", "Rescoring after OMI pass")
            _flush_sale_geo(data, sale_path)

        from enrich_geo import current_pois_version
        pois_version = current_pois_version(city)

        def _needs_overpass(l):
            cached = _ecache.get(l.get("source", "sale"), l["id"])
            return _geo_needs_enrich(l, cached, pois_version)

        # Match the dashboard preview exactly — same _has_geocodable_data the
        # rental worker (and _count_pending_for) use. The old loose check
        # ("coords OR any address string") swept up Idealista listings whose
        # only address was "Posizione approssimativa.", inflating the
        # processed count to 8× the preview.
        need_idx = [
            i for i, l in enumerate(data)
            if _needs_overpass(l) and _has_geocodable_data(l)
        ]
        _mark_progress(n_omi, len(need_idx) + n_omi)
        if need_idx:
            _geo_set_phase(slot, "geocoding")
        print(f"  [geo-sale][{city}] background enrichment: {len(need_idx)} listings to process")

        from enrich_geo import enrich_batch as _enrich_batch

        WORKERS    = 8
        n_needs_geocoding_sale = sum(
            1 for i in need_idx
            if not (data[i].get("latitude") and data[i].get("longitude"))
        )
        CHUNK_SIZE = 24 if n_needs_geocoding_sale > 50 else 500
        done_count = 0
        placed_count = 0

        for chunk_start in range(0, len(need_idx), CHUNK_SIZE):
            if _geo_stop_requested(_geo_sale_stop):
                print(f"  [geo-sale][{city}] stopped by request")
                break

            chunk_idxs     = need_idx[chunk_start:chunk_start + CHUNK_SIZE]
            chunk_listings = [data[i] for i in chunk_idxs]

            geo_results = _enrich_batch(chunk_listings, max_workers=WORKERS)

            cache_entries = []
            chunk_placed = 0
            for idx, geo in zip(chunk_idxs, geo_results):
                if _geo_unplaced(geo):
                    cache_entries.append(("sale", data[idx]["id"], _geo_failed_entry(data[idx])))
                    continue
                data[idx].update(geo)
                cache_entries.append(("sale", data[idx]["id"], geo))
                chunk_placed += 1

            _ecache.bulk_save(cache_entries)
            done_count += len(chunk_idxs)
            placed_count += chunk_placed
            _mark_progress(n_omi + done_count, slot["total"])

            # Cross-process flock + merge-by-id.
            if chunk_placed:
                _atomic_merge_write(data, sale_path)
            print(f"  [geo-sale][{city}] {done_count}/{len(need_idx)} done")

        if _geo_stop_requested(_geo_sale_stop):
            return

        _mark_progress(slot["total"], slot["total"])
        if n_omi == 0 and n_backfill == 0 and placed_count == 0:
            print(f"  [geo-sale][{city}] nothing placed ({done_count} tried) — skipping rescore")
            return
        # OMI/backfill pass already rescored + flushed; only rescore again
        # if the chunk loop added geo data on top of it.
        if placed_count > 0:
            _geo_set_phase(slot, "rescoring")
            _flush_sale_geo(data, sale_path)
        _geo_set_phase(slot, "pushing")
        try:
            from supabase_sync import push_local_json
            push_local_json(sale_path, "sale")
        except Exception as exc:
            print(f"  [geo-sale][{city}] supabase push after enrich failed: {exc}")
        print(f"  [geo-sale][{city}] enrichment complete: {n_omi + done_count} done")

    except Exception as exc:
        slot["error"] = str(exc)
        if city == "milano":
            _geo_sale_status["error"] = str(exc)
        print(f"  [geo-sale][{city}] worker crashed: {exc}")
    finally:
        slot["running"] = False
        if slot.get("error"):
            slot["state"] = "error"
        elif _geo_stop_requested(_geo_sale_stop):
            slot["state"] = "stopped"
        else:
            slot["state"] = "done"
        slot["phase"]       = None
        slot["phase_label"] = None
        slot["finished_at"] = _time.time()
        if city == "milano":
            _geo_sale_status["running"] = False
        _invalidate_pending_cache(city, "sale")

def _load_env():
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            import os as _os
            _os.environ.setdefault(key.strip(), val.strip())

def _has_idealista_creds() -> bool:
    _load_env()
    import os as _os
    return bool(_os.environ.get("IDEALISTA_KEY") and _os.environ.get("IDEALISTA_SECRET"))


@app.route("/api-ping")
def api_ping():
    """Lightweight liveness probe — returns 200 only on the local Flask server.
    Netlify is configured to return 404 for this path.
    The dashboard JS uses this to switch between live-API and static-read-only modes."""
    return jsonify({"ok": True, "mode": "api"})


@app.route("/")
def index():
    # Force the browser to re-fetch the dashboard on every navigation so
    # users always see the latest layout. Safari in particular caches
    # localhost responses aggressively even on Cmd+Shift+R, which made
    # post-deploy UI changes look "missing" until the browser cache was
    # manually purged.
    resp = send_file(DASHBOARD_DIR / "index.html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"]        = "no-cache"
    resp.headers["Expires"]       = "0"
    return resp


@app.route("/listings")
def listings():
    path = DASHBOARD_DIR / "latest.json"
    if not path.exists():
        return jsonify([])
    return send_file(path, mimetype="application/json")


@app.route("/status")
def status():
    return jsonify({"running": _fetch_running})


@app.route("/favourites")
def favourites():
    return send_file(DASHBOARD_DIR / "favourites.html")


@app.route("/full.html")
def full_dashboard():
    """The pre-2026-10-14 dashboard with sales / investor / valuation (parked)."""
    return send_file(DASHBOARD_DIR / "full.html")


@app.route("/manifest.json")
@app.route("/focus_areas.json")
@app.route("/la_maddalena_sea.json")
@app.route("/icon-192.png")
@app.route("/icon-512.png")
@app.route("/favicon.svg")
@app.route("/favicon-32.png")
@app.route("/apple-touch-icon.png")
def dashboard_root_files():
    """PWA manifest + icons the page links from the site root (Cloudflare
    serves them from dashboard/; locally they were 404s)."""
    return send_file(DASHBOARD_DIR / request.path.lstrip("/"))


@app.route("/assets/<path:fname>")
def dashboard_assets(fname):
    """The dashboard's CSS/JS files (dashboard/assets/)."""
    path = (DASHBOARD_DIR / "assets" / fname).resolve()
    if not str(path).startswith(str((DASHBOARD_DIR / "assets").resolve())) or not path.is_file():
        return jsonify({"error": "not found"}), 404
    resp = send_file(path)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


_rentals_payload_cache: dict = {}   # (path, mtime, visible) → (etag, gzip bytes, raw bytes)


# The grid never reads these (sales-era and scorer-internal fields)...
_RENTALS_UNUSED = frozenset({
    "omi_descr", "geo_pois_version", "fetched_at", "comps_label", "comps_condition_group",
    "vs_omi_label", "effective_psqm_rent", "ask_psqm_effective", "suggested_rent_psqm",
    "effective_rent_mo", "metro_walk_routed", "score_was_capped", "boosted_price_score",
    "is_below_ground", "is_ground_floor", "condo_pct_of_rent", "last_seen_date",
    "omi_compr_max", "omi_compr_min", "omi_compr_mid", "vs_omi_rent_pct", "city_label",
    "city_key", "omi_loc_mid", "is_misrepresented_address", "vs_omi_pct", "ldi_bonus",
    "score_geo", "ldi_score", "is_nuda_proprieta", "is_outside_city", "is_auction", "is_fake",
})
# ...and these are the heaviest, needed only when one listing's Details
# opens (/rentals/extras). ?slim=1 drops both: ~43 MB → ~17 MB per load.
_RENTALS_ON_DEMAND = ("photos", "comps_ids", "score_reasons", "description")
_rentals_extras: dict = {}          # {"key": (path, mtime), "rows": {id: json bytes}}


def _rentals_payload(path: Path, visible: bool, slim: bool = False) -> tuple[str, bytes, bytes]:
    """The rentals file as served: visible rows only when asked (the file
    also keeps ~18k archived rows the grid never shows), compact JSON, and
    a gzip copy — 87 MB → ~4 MB over the wire (~2.5 MB slim). Cached per
    file version; a slim build also caches every row's on-demand fields."""
    import gzip
    mtime = path.stat().st_mtime_ns
    key = (str(path), mtime, visible, slim)
    hit = _rentals_payload_cache.get(key)
    if hit:
        return hit
    rows = _json.loads(path.read_text())
    if slim:
        _rentals_extras["key"] = (str(path), mtime)
        _rentals_extras["rows"] = {
            str(l.get("id")): _json.dumps(
                {"id": l.get("id"), **{k: l[k] for k in _RENTALS_ON_DEMAND if k in l}},
                ensure_ascii=False, separators=(",", ":")).encode()
            for l in rows}
        drop = _RENTALS_UNUSED.union(_RENTALS_ON_DEMAND)
        rows = [{k: v for k, v in l.items() if k not in drop} for l in rows]
    if visible:
        rows = [l for l in rows if not l.get("is_stale")]
    raw = _json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
    hit = (f'"{mtime}-{int(visible)}-{int(slim)}"', gzip.compress(raw, compresslevel=5), raw)
    _rentals_payload_cache.clear()          # one version at a time — they're big
    _rentals_payload_cache[key] = hit
    return hit


@app.route("/rentals")
def rentals():
    """
    Serve the per-city rentals JSON. The dashboard passes ?city=…; we
    resolve via _resolve_city_path so Milan falls back to the legacy
    `rentals_latest.json` when the new `milano_rentals_latest.json` hasn't
    been written yet. Empty array on miss — the JS layer falls through to
    Supabase, which always knows the city.

    ?visible=1 drops archived (is_stale) rows. Gzipped when the browser
    accepts it; ETag lets an unchanged file come back as a 304.
    """
    city = (request.args.get("city") or "milano").lower()
    path = _resolve_city_path(city, "rental")
    if not path.exists():
        return jsonify([])
    etag, gz, raw = _rentals_payload(path, request.args.get("visible") == "1",
                                     request.args.get("slim") == "1")
    if request.headers.get("If-None-Match") == etag:
        return Response(status=304, headers={"ETag": etag})
    use_gz = "gzip" in (request.headers.get("Accept-Encoding") or "")
    resp = Response(gz if use_gz else raw, mimetype="application/json")
    if use_gz:
        resp.headers["Content-Encoding"] = "gzip"
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Vary"] = "Accept-Encoding"
    return resp


@app.route("/rentals/extras")
def rentals_extras():
    """Photos, comparable ids, score reasons and description for the given
    ids (?ids=a,b) — what a slim /rentals load leaves out, for Details."""
    city = (request.args.get("city") or "milano").lower()
    ids = [i for i in (request.args.get("ids") or "").split(",") if i]
    path = _resolve_city_path(city, "rental")
    if not ids or not path.exists():
        return jsonify([])
    if _rentals_extras.get("key") != (str(path), path.stat().st_mtime_ns):
        _rentals_payload(path, True, True)
    found = [_rentals_extras["rows"][i] for i in ids if i in _rentals_extras.get("rows", {})]
    return Response(b"[" + b",".join(found) + b"]", mimetype="application/json")


@app.route("/rentals/by-ids")
def rentals_by_ids():
    """Rows for the given ids (?ids=a,b,c), archived ones included — the
    favourites page needs a handful, not the whole file."""
    city = (request.args.get("city") or "milano").lower()
    ids = {i for i in (request.args.get("ids") or "").split(",") if i}
    path = _resolve_city_path(city, "rental")
    if not ids or not path.exists():
        return jsonify([])
    return jsonify([l for l in _json.loads(path.read_text()) if str(l.get("id")) in ids])


# ── Saved items (favourites, collections) — local copy ───────────────────────
# The dashboard keeps them in localStorage; locally it also mirrors them here
# so they survive a cleared browser or another browser on this machine.
USER_DATA_PATH = BASE_DIR / "user_data.json"
_USER_DATA_KEYS = {"rentFavourites", "favourites", "collections", "saleFavourites", "savedSearches"}
_user_data_lock = threading.Lock()


@app.route("/api/user-data", methods=["GET"])
def user_data_get():
    try:
        return jsonify(_json.loads(USER_DATA_PATH.read_text()))
    except (OSError, ValueError):
        return jsonify({})


@app.route("/api/user-data/<name>", methods=["PUT"])
def user_data_put(name):
    if name not in _USER_DATA_KEYS:
        return jsonify({"error": "unknown key"}), 400
    # One write at a time: a heart and a collection saved together (Saved's
    # undo, choosing flats) arrive as two PUTs, and the second one read the
    # file before the first wrote it — the heart was lost (2026-10-31).
    with _user_data_lock:
        try:
            data = _json.loads(USER_DATA_PATH.read_text())
        except (OSError, ValueError):
            data = {}
        data[name] = request.get_json(silent=True)
        tmp = USER_DATA_PATH.with_suffix(".json.tmp")
        tmp.write_text(_json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(USER_DATA_PATH)
    return jsonify({"ok": True})


# ── Email alerts (Supabase digest_filters) ───────────────────────────────────
# Migration 013 closed digest_filters to the public key; the local dashboard
# manages alerts through here with the service key from .env.
@app.route("/api/digest-filters", methods=["GET", "POST", "PATCH", "DELETE"])
def digest_filters_proxy():
    import os as _os
    import urllib.error
    import urllib.request
    _load_env()
    base = (_os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = _os.environ.get("SUPABASE_SERVICE_KEY") or ""
    if not base or not key:
        return jsonify({"error": "SUPABASE_URL / SUPABASE_SERVICE_KEY not set"}), 503
    url = f"{base}/rest/v1/digest_filters"
    if request.query_string:
        url += "?" + request.query_string.decode()
    headers = {"apikey": key, "Authorization": f"Bearer {key}",
               "Content-Type": "application/json"}
    if request.headers.get("Prefer"):
        headers["Prefer"] = request.headers["Prefer"]
    body = request.get_data() if request.method in ("POST", "PATCH") else None
    req = urllib.request.Request(url, data=body, headers=headers, method=request.method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return Response(r.read(), status=r.status,
                            mimetype=r.headers.get("Content-Type") or "application/json")
    except urllib.error.HTTPError as e:
        return Response(e.read(), status=e.code, mimetype="application/json")


_photo_fb_timer = None


def _rescore_after_feedback() -> None:
    """A verdict can lift a cap too (contradicts → confirms): rescore the
    rentals a minute after the last one, once for a run of verdicts."""
    global _photo_fb_timer
    if _photo_fb_timer is not None:
        _photo_fb_timer.cancel()

    def _run():
        try:
            from fetch_rentals import rescore_output
            rescore_output()
        except Exception as exc:
            print(f"  [photo-feedback] rescore failed: {exc}")
    _photo_fb_timer = threading.Timer(60, _run)
    _photo_fb_timer.daemon = True
    _photo_fb_timer.start()


@app.route("/api/photo-feedback", methods=["GET", "POST"])
def api_photo_feedback():
    """The user's verdicts on listings' photos (Details → "Tu cosa ne
    pensi?"). POST {"id", "deal": confirms|doubt|contradicts|null, "note",
    "grade", "casa_vera": yes|almost|no|null}:
    stored in photo_feedback_milano.json (photo_eval.save_feedback), applied
    to that listing's row at once (scoring.apply_photo_verdict — theirs wins
    over Sonnet's) and taught to the next readings (photo_eval.calibration_text)."""
    import fcntl
    import photo_eval as _pe
    if request.method == "GET":
        return jsonify(_pe.load_feedback())
    body = request.get_json(silent=True) or {}
    lid = str(body.get("id") or "")
    for path in (data_dir.listings_path("milano", "rental"), data_dir.listings_path("milano", "sale")):
        with open(path.with_suffix(path.suffix + ".lock"), "w") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                rows = _json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            row = next((l for l in rows if str(l.get("id")) == lid), None)
            if row is None:
                continue
            entry = _pe.save_feedback(row, body.get("deal"), body.get("note") or "", body.get("grade"),
                                      body.get("casa_vera"))
            import scoring as _sc
            cap = _sc._load_settings().get("photo_contradicts_cap", 69)
            _st = _sc._load_settings()
            _sc.apply_photo_verdict(row, _sc.load_photo_evals(), cap, _st.get("photo_grade_cap_max", 4),
                                    _st.get("photo_grade_points", 0), _st.get("w_property", 0.25))
            _sc.apply_gem_rule(row)
            from dashboard_io import write_snapshot
            write_snapshot(path, rows)
        if "rentals" in path.name:
            _rescore_after_feedback()
        fields = {k: row.get(k) for k in _sc.PHOTO_FIELDS + ("score_total", "good_value", "hidden_gem", "score_cap_reason")}
        return jsonify({"feedback": entry, "listing": fields})
    return jsonify({"error": "listing not found"}), 404


_photo_status_cache: dict = {}


@app.route("/api/photo-status")
def api_photo_status():
    """Tools → photo reading: today's readings vs the daily budget, the
    queue, a reading in progress (photo_eval.status). Cached 20 s."""
    import time as _t
    hit = _photo_status_cache.get("v")
    if hit and _t.time() - hit[0] < 20:
        return jsonify(hit[1])
    import photo_eval as _pe
    st = _pe.status()
    _photo_status_cache["v"] = (_t.time(), st)
    return jsonify(st)


@app.route("/api/sale-areas", methods=["GET", "POST"])
def api_sale_areas():
    """The areas (and price / rooms filters) the scanners read for sales —
    sales_scan.py, saved in focus_areas.json. POST {"immobiliare": [macro
    slugs], "max_price"?, "min_rooms"?}; the Idealista zones follow."""
    import sales_scan
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        cfg = sales_scan.set_sale_areas(body.get("immobiliare") or [],
                                        body.get("max_price"), body.get("min_rooms"))
    else:
        cfg = sales_scan.config()
    return jsonify({"selected": cfg.get("immobiliare") or [], "idealista": cfg.get("idealista") or [],
                    "max_price": cfg.get("max_price"), "min_rooms": cfg.get("min_rooms"),
                    "areas": sales_scan.available_areas()})


@app.route("/sales")
def sales():
    """Per-city sales JSON. Same resolution rules as /rentals."""
    city = (request.args.get("city") or "milano").lower()
    path = _resolve_city_path(city, "sale")
    if not path.exists():
        return jsonify([])
    # Revalidate every time (a 304 when unchanged): without it the browser
    # kept a copy from before a rescore and showed the old sales.
    return send_file(path, mimetype="application/json", max_age=0)


SCAN_PREFS_PATH      = BASE_DIR / "scan_prefs.json"
SALE_PREFS_PATH      = BASE_DIR / "sale_fetch_prefs.json"

def _build_scanner_cmd(body: dict, city: str = "milano") -> list:
    """Build the fetch_rentals.py --daemon command from a prefs dict.
    Areas are NOT passed here — fetch_rentals.py reads active areas from
    area_settings_{city}.json (falling back to area_settings.json for
    Milan) via _load_active_areas()."""
    cmd = [sys.executable, "-u", str(BASE_DIR / "fetch_rentals.py"),
           "--daemon", "--city", city]
    if body.get("max_rent"):
        cmd += ["--max-rent",  str(int(body["max_rent"]))]
    if body.get("min_rooms"):
        cmd += ["--min-rooms", str(int(body["min_rooms"]))]
    if body.get("pages"):
        cmd += ["--pages",     str(int(body["pages"]))]
    if body.get("email"):
        cmd.append("--email")
    return cmd


def _start_scanner_proc(prefs: dict, city: str = "milano") -> subprocess.Popen:
    cmd    = _build_scanner_cmd(prefs, city)
    log_fh = open(BASE_DIR / "scanner.log", "a")
    return subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=log_fh, stderr=log_fh)


def _start_idealista_proc(prefs: dict, city: str = "milano") -> subprocess.Popen:
    cmd = [sys.executable, "-u", str(BASE_DIR / "fetch_idealista.py"),
           "--daemon", "--city", city]
    # Areas are driven by area_settings_{city}.json — not passed here.
    if prefs.get("max_rent"):
        cmd += ["--max-rent",  str(int(prefs["max_rent"]))]
    if prefs.get("min_rooms"):
        cmd += ["--min-rooms", str(int(prefs["min_rooms"]))]
    if prefs.get("pages"):
        cmd += ["--pages",     str(int(prefs["pages"]))]
    log_fh = open(BASE_DIR / "scanner_idealista.log", "a")
    return subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=log_fh, stderr=log_fh)


@app.route("/scan-prefs", methods=["GET"])
def get_scan_prefs():
    if SCAN_PREFS_PATH.exists():
        return send_file(SCAN_PREFS_PATH, mimetype="application/json")
    return jsonify({})


@app.route("/scan-prefs", methods=["POST"])
def save_scan_prefs():
    body = request.get_json(silent=True) or {}
    SCAN_PREFS_PATH.write_text(_json.dumps(body, indent=2))
    return jsonify({"saved": True})


@app.route("/sale-fetch-prefs", methods=["GET"])
def get_sale_fetch_prefs():
    if SALE_PREFS_PATH.exists():
        return send_file(SALE_PREFS_PATH, mimetype="application/json")
    return jsonify({})


@app.route("/sale-fetch-prefs", methods=["POST"])
def save_sale_fetch_prefs():
    body = request.get_json(silent=True) or {}
    SALE_PREFS_PATH.write_text(_json.dumps(body, indent=2))
    return jsonify({"saved": True})


@app.route("/start-scanner", methods=["POST"])
def start_scanner():
    """
    Start the rentals scanner. Accepts:
      pages, max_rent, min_rooms, email  → forwarded to fetch_rentals.py
      cities: [list]                     → multi-city; defaults to ["milano"]
                                           for back-compat with old POST bodies
    The first city in `cities` is the one the persistent --daemon process
    targets. Additional cities are spawned as separate processes that exit
    once the scan completes — they don't loop on a 60-minute cadence.
    """
    global _scanner_proc, _idealista_proc, _scanner_wanted, _scanner_body, _scanner_city
    with _scanner_lock:
        if _scanner_proc and _scanner_proc.poll() is None:
            return jsonify({"error": "already running", "pid": _scanner_proc.pid}), 409
        if _idealista_proc and _idealista_proc.poll() is None:
            # The Immobiliare daemon died but Idealista's didn't: starting
            # both would run two Idealista daemons. The watchdog restarts it.
            return jsonify({"error": "already running", "pid": _idealista_proc.pid}), 409
        body   = request.get_json(silent=True) or {}
        cities = body.get("cities") or ["milano"]
        if not isinstance(cities, list) or not cities:
            cities = ["milano"]
        primary = cities[0]
        # Persist prefs (without areas — areas are owned by area_settings.json)
        prefs_to_save = {k: v for k, v in body.items() if k != "areas"}
        SCAN_PREFS_PATH.write_text(_json.dumps(prefs_to_save, indent=2))
        _scanner_proc = _start_scanner_proc(body, primary)
        result = {"started": True, "pid": _scanner_proc.pid, "primary_city": primary}
        # Always start the Idealista daemon alongside Immobiliare.
        # (fetch_idealista.py uses browser automation — no API credentials needed)
        _idealista_proc = _start_idealista_proc(body, primary)
        result["idealista_pid"] = _idealista_proc.pid
        _scanner_wanted, _scanner_body, _scanner_city = True, dict(body), primary
        for w in _watchdog.values():
            w.update(down_since=None, exit_code=None, restarts=[])
        # Extra cities: one-shot subprocess each (no --daemon so they exit
        # once their pass is done). These show up in scanner.log alongside
        # the daemon. They run in parallel — fetch_rentals.py is mostly
        # network-bound on Immobiliare, so 4 concurrent processes still
        # fit comfortably under the site's rate limits.
        #
        # CRITICAL: park each Popen handle in _scanner_extras so
        # /stop-scanner can terminate the whole fleet. Previously only
        # `.pid` was collected and the handle was dropped, so terminate()
        # never reached the extras + they kept cron-firing every 60 min
        # as orphans after Stop. Filter dead entries first so the list
        # doesn't grow unbounded across many Start clicks.
        _scanner_extras[:] = [p for p in _scanner_extras if p and p.poll() is None]
        extras = []
        for c in cities[1:]:
            try:
                proc = _start_scanner_proc(body, c)
                _scanner_extras.append(proc)
                extras.append(proc.pid)
            except Exception as exc:
                print(f"[start-scanner] {c} failed: {exc}")
        if extras:
            result["extra_pids"] = extras
        return jsonify(result)


def _daemon_watchdog() -> None:
    """Restart a scanner daemon that died while the scanner is meant to run
    (see _scanner_wanted). Backs off 1, 2, 4… minutes; gives up after
    WATCHDOG_MAX_RESTARTS in 24 h and leaves the status saying it's down."""
    global _scanner_proc, _idealista_proc
    while True:
        _time.sleep(30)
        try:
            with _scanner_lock:
                if not _scanner_wanted:
                    continue
                for source in ("immobiliare", "idealista"):
                    proc = _scanner_proc if source == "immobiliare" else _idealista_proc
                    w = _watchdog[source]
                    if proc is None:
                        continue
                    if proc.poll() is None:
                        w["down_since"] = None
                        continue
                    now = _time.time()
                    if not w["down_since"]:
                        w["down_since"], w["exit_code"] = now, proc.returncode
                        print(f"[watchdog] {source} daemon (pid {proc.pid}) exited "
                              f"with {proc.returncode}", flush=True)
                    w["restarts"] = [t for t in w["restarts"] if now - t < 86400]
                    if len(w["restarts"]) >= WATCHDOG_MAX_RESTARTS:
                        continue
                    if now - w["down_since"] < 60 * 2 ** len(w["restarts"]):
                        continue
                    start = _start_scanner_proc if source == "immobiliare" else _start_idealista_proc
                    new = start(_scanner_body, _scanner_city)
                    if source == "immobiliare":
                        _scanner_proc = new
                    else:
                        _idealista_proc = new
                    w["restarts"].append(now)
                    w["down_since"] = None
                    print(f"[watchdog] restarted the {source} daemon (pid {new.pid}, "
                          f"{len(w['restarts'])} in 24 h)", flush=True)
        except Exception as exc:
            print(f"[watchdog] {type(exc).__name__}: {exc}", flush=True)


def _watchdog_status(source: str) -> dict:
    from datetime import datetime as _dt
    w = _watchdog[source]
    return {
        "down_since": (_dt.fromtimestamp(w["down_since"]).isoformat(timespec="seconds")
                       if w["down_since"] else None),
        "exit_code": w["exit_code"],
        "restarts_24h": sum(1 for t in w["restarts"] if _time.time() - t < 86400),
        "gave_up": bool(w["down_since"]) and len(w["restarts"]) >= WATCHDOG_MAX_RESTARTS,
    }


@app.route("/stop-scanner", methods=["POST"])
def stop_scanner():
    """
    Stop everything the rentals scanner started:
      • primary city's --daemon process (_scanner_proc)
      • Idealista daemon (_idealista_proc)
      • every extra-city subprocess parked in _scanner_extras
      • any orphan fetch_rentals.py / fetch_idealista.py left from a
        previous api.py session (sweep by process-name match — catches
        the daemons that survived an api.py restart and kept cron-
        firing every 60 min as ghosts)
    """
    global _scanner_proc, _idealista_proc, _scanner_wanted
    with _scanner_lock:
        _scanner_wanted = False          # the watchdog leaves them stopped
        stopped = []
        if _scanner_proc and _scanner_proc.poll() is None:
            _scanner_proc.terminate()
            stopped.append(_scanner_proc.pid)
        if _idealista_proc and _idealista_proc.poll() is None:
            _idealista_proc.terminate()
            stopped.append(_idealista_proc.pid)
        for p in _scanner_extras:
            if p and p.poll() is None:
                try:
                    p.terminate()
                    stopped.append(p.pid)
                except Exception as exc:
                    print(f"[stop-scanner] extra terminate failed: {exc}")
        _scanner_extras.clear()
        # Backstop sweep — catches orphan daemons whose Popen handles
        # we lost (api.py restart, OS reaped the proc, etc.).
        for pid in _sweep_orphan_scanner_pids():
            stopped.append(pid)
        if stopped:
            return jsonify({"stopped": True, "pids": stopped})
    return jsonify({"stopped": False, "reason": "not running"})


# Tools → Scanner, one block per "worker": 1 zone slots, 2 new-listing
# search, 3 listing pages (costs, galleries), 4 photo reading — what each
# did last, today, and next, plus progress on the listings at photo_eval's
# bar (or Hidden Gems). Recomputed at most once a minute (parses the file).
_pipeline_cache: dict = {"at": 0.0, "data": None}


def _subito_status(today: str, _fs=None, every: int | None = None) -> dict:
    """The Subito.it pass (fetch_subito) — or, given its module, the
    Casa.it one (fetch_casait): last run, new today, next."""
    if _fs is None:
        import fetch_subito as _fs
    every = every or _fs.SUBITO_EVERY_SEC
    from datetime import datetime as _dt
    out: dict = {"today_new": 0}
    if _fs.LOG_PATH.exists():
        for line in _fs.LOG_PATH.read_text().splitlines()[-50:]:
            try:
                r = _json.loads(line)
            except ValueError:
                continue
            out["last"] = {k: r.get(k) for k in ("at", "pages", "total_pages", "kept", "new", "complete", "blocked",
                                                 "zone", "details")}
            out["today_new"] += (r.get("new") or 0) if str(r.get("at", ""))[:10] == today else 0
    st = _fs._state()
    nxt = max((st.get("at") or 0) + every, st.get("pause_until") or 0)
    if nxt:
        out["next"] = _dt.fromtimestamp(nxt).isoformat(timespec="minutes")
    out["paused"] = (st.get("pause_until") or 0) > _time.time()
    return out


def _casait_status(today: str) -> dict:
    import fetch_casait as _fc
    return _subito_status(today, _fc, _fc.CASAIT_EVERY_SEC)


@_single_flight
def _pipeline_status() -> dict:
    if _pipeline_cache["data"] is not None and _time.time() - _pipeline_cache["at"] < 60:
        return _pipeline_cache["data"]
    import re as _re
    from datetime import date as _date, datetime as _dt, timedelta as _td
    out: dict = {}
    try:
        import listing_details as _ld
        import photo_eval as _pe
        from fetch_rentals import DISCOVER_EVERY_SEC
        today = _date.today().isoformat()
        cache = _ld.load_cache(slim=True)     # flags and dates only
        results = _pe.load_results()
        rows = _json.loads(data_dir.listings_path("milano", "rental").read_text())
        top = {"listings": 0, "page_read": 0, "costs_known": 0, "photos_read": 0, "photos_waiting": 0}
        for l in rows:
            if l.get("is_stale") or l.get("excluded") or not ((l.get("score_total") or 0) >= _pe.MIN_SCORE or l.get("hidden_gem")):
                continue
            top["listings"] += 1
            e = cache.get(str(l.get("id"))) or {}
            top["page_read"] += bool((e.get("fields") or {}).get("costs_read") or e.get("gone"))
            top["costs_known"] += bool(l.get("spese_condominiali") or l.get("condo_included") or l.get("heating_mo"))
            urls = _pe.photo_urls(l)
            r = results.get(str(l.get("id"))) or {}
            done = bool(r) and r.get("fingerprint") == _pe.fingerprint(urls)
            top["photos_read"] += done
            top["photos_waiting"] += (not done and len(urls) >= _pe.MIN_PHOTOS)

        sites: dict = {s: {"slot": {"today": 0, "new_today": 0}, "discover": {"today": 0, "new_today": 0},
                           "pages": {}} for s in ("immobiliare", "idealista")}
        log_path = BASE_DIR / "scan_slots_milano.jsonl"
        if log_path.exists():
            for line in log_path.read_text().splitlines()[-400:]:
                try:
                    r = _json.loads(line)
                except ValueError:
                    continue
                site = sites.get(r.get("source") or "immobiliare")
                if not site:
                    continue
                is_today = str(r.get("at", ""))[:10] == today
                d = r.get("discover")
                if d:
                    site["discover"]["last"] = {"at": r["at"], "pages": d.get("pages"), "new": d.get("new")}
                    site["discover"]["today"] += is_today
                    site["discover"]["new_today"] += (d.get("new") or 0) if is_today else 0
                if r.get("area"):
                    site["slot"]["last"] = {"at": r["at"], "area": r["area"], "new": r.get("new"),
                                            "hidden": r.get("hidden", 0), "complete": r.get("complete")}
                    site["slot"]["today"] += is_today
                    site["slot"]["new_today"] += (r.get("new_via_sweep") or 0) if is_today else 0
        for src, log in (("immobiliare", "scanner.log"), ("idealista", "scanner_idealista.log")):
            try:
                with open(BASE_DIR / log, "rb") as fh:
                    fh.seek(max(0, (BASE_DIR / log).stat().st_size - 200_000))
                    tail = fh.read().decode(errors="replace")
                m = _re.findall(r"Next slot at (\d{4}-\d\d-\d\d \d\d:\d\d)", tail)
                if m:
                    sites[src]["slot"]["next"] = m[-1].replace(" ", "T")
            except OSError:
                pass
            last_d = (sites[src]["discover"].get("last") or {}).get("at")
            if last_d:
                sites[src]["discover"]["next"] = (_dt.fromisoformat(last_d) + _td(seconds=DISCOVER_EVERY_SEC)).isoformat(timespec="minutes")
            try:
                sites[src]["pages"] = _json.loads(_ld._drip_status_path(src).read_text())
            except (OSError, ValueError):
                pass
            sites[src]["pages"]["read_today"] = sum(1 for v in cache.values()
                                                    if v.get("fetched_at") == today and v.get("source") == src)
        photos: dict = {"today": sum(1 for r in results.values() if str(r.get("read_at") or "")[:10] == today)}
        runs = _pe.CACHE / "runs.jsonl"
        if runs.exists():
            last = runs.read_text().strip().splitlines()[-1:]
            if last:
                r = _json.loads(last[0])
                photos["last"] = {"at": r.get("at"), "listings": r.get("listings"), "stored": r.get("stored")}
        out = {"min_score": _pe.MIN_SCORE, "top": top, "sites": sites, "photos": photos,
               "subito": _subito_status(today),
               "casait": _casait_status(today)}
    except Exception as exc:
        out = {"error": f"{type(exc).__name__}: {exc}"}
    _pipeline_cache.update(at=_time.time(), data=out)
    return out


def _marker_alive(path: Path) -> bool:
    """A scan marker whose daemon (the pid it holds) is still alive. A daemon
    killed mid-slot leaves its marker behind — on 2026-10-25 that kept the
    API "busy" for hours and blocked every restart."""
    try:
        pid = int(path.read_text().strip() or 0)
    except (OSError, ValueError):
        return False
    if not pid:
        return True                  # an old marker without a pid: trust it
    import os as _os
    try:
        _os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


STALE_ZONE_HOURS = 24
_stale_zones_cache: dict = {}


def _stale_priority_zones() -> list:
    """The user's zones (fetch_rentals.priority_areas) not read in full for
    over STALE_ZONE_HOURS, per site, oldest first: [{source, area, label,
    swept_at}]. The dashboard turns the scanner status amber on any
    (2026-12-13, the user: "almeno una volta al giorno"). Cached 5 min:
    priority_areas reads the rentals file."""
    now = _time.time()
    hit = _stale_zones_cache.get("v")
    if hit and now - hit[0] < 300:
        return hit[1]
    out = []
    try:
        from fetch_rentals import priority_areas, _coverage_path
        from area_slug_mapper import prettify_slug
        cov = _json.loads(_coverage_path().read_text())
        for source in ("immobiliare", "idealista"):
            entry = cov.get(source) or {}
            for area in sorted(priority_areas(source) & set(entry.get("areas") or [])):
                at = (entry.get("swept_at") or {}).get(area) or 0
                if now - at > STALE_ZONE_HOURS * 3600:
                    out.append({"source": source, "area": area, "label": prettify_slug(area),
                                "swept_at": _time.strftime("%Y-%m-%dT%H:%M:%S", _time.localtime(at)) if at else None})
        out.sort(key=lambda z: z["swept_at"] or "")
    except Exception as exc:
        print(f"  [status] stale zones: {exc}", flush=True)
    _stale_zones_cache["v"] = (now, out)
    return out


@app.route("/scanner-status")
def scanner_status():
    running_immo      = _scanner_proc   is not None and _scanner_proc.poll()   is None
    running_idealista = _idealista_proc is not None and _idealista_proc.poll() is None

    immo_st  = {"running": running_immo}
    ideal_st = {"running": running_idealista}

    for st, path in [(immo_st,  BASE_DIR / "scanner_status.json"),
                     (ideal_st, BASE_DIR / "scanner_status_idealista.json")]:
        if path.exists():
            try:
                st.update(_json.loads(path.read_text()))
            except Exception:
                pass

    immo_st["running"]  = running_immo
    ideal_st["running"] = running_idealista
    # `running` = the daemon process is alive (always, in daily mode);
    # `scanning` = a scan is in progress right now (marker the daemon writes).
    immo_st["scanning"]  = running_immo and _marker_alive(BASE_DIR / ".scan_running_immobiliare")
    ideal_st["scanning"] = running_idealista and _marker_alive(BASE_DIR / ".scan_running_idealista")
    # A daemon that died while the scanner is meant to run (the watchdog
    # restarts it): `running` alone hid a dead one behind the other.
    immo_st.update(_watchdog_status("immobiliare"))
    ideal_st.update(_watchdog_status("idealista"))
    # phys_footprint, the number that matters (RSS hides swapped memory).
    # api.py isn't restarted on memory: that would also stop the daemons.
    from memory_guard import footprint_mb
    immo_st["memory_mb"]  = round(footprint_mb(_scanner_proc.pid) or 0) if running_immo else None
    ideal_st["memory_mb"] = round(footprint_mb(_idealista_proc.pid) or 0) if running_idealista else None

    # Top-level fields from immobiliare (for backward compat with existing JS)
    result = {
        "running":     running_immo or running_idealista,
        "scanning":    immo_st["scanning"] or ideal_st["scanning"],
        "last_run":    max(filter(None, [immo_st.get("last_run"), ideal_st.get("last_run")]), default=None),
        "new_count":   immo_st.get("new_count", 0),
        "total_seen":  immo_st.get("total_seen", 0),
        "immobiliare": immo_st,
        "idealista":   ideal_st,
        "geo_enrich":       dict(_geo_status),       # live rentals enrichment progress
        "geo_sale_enrich":  dict(_geo_sale_status),  # live sales enrichment progress
        # Multi-city queue + per-(city, kind) state. The Settings panel
        # renders one row per slot; `queue` is the not-yet-started list.
        "geo_jobs": {k: dict(v) for k, v in _geo_jobs.items()},
        "geo_queue": [{"city": c, "kind": k} for c, k in list(_geo_queue)],
        "geo_queue_running": bool(_geo_orchestrator_thread
                                  and _geo_orchestrator_thread.is_alive()),
        # Per-(city, kind) preview: how many listings the worker WOULD
        # process if the user clicked Run-all right now. Recounted at most
        # every _GEO_PENDING_POLL_SEC seconds, and whenever a worker
        # finishes (so post-enrichment the row drops to 0).
        "geo_pending": _all_pending(),
        "pipeline": _pipeline_status(),
        "stale_zones": _stale_priority_zones() if (running_immo or running_idealista) else [],
        "api_memory_mb": round(footprint_mb() or 0),
    }
    return jsonify(result)


# ── Sales fetch endpoints ─────────────────────────────────────────────────────

def _start_sale_fetch_proc(prefs: dict) -> subprocess.Popen:
    cmd = [sys.executable, "-u", str(BASE_DIR / "fetch_listings.py")]
    cities = prefs.get("cities") or ["milano"]
    if len(cities) == 1:
        cmd += ["--city", cities[0]]
    else:
        cmd += ["--cities"] + cities
    if prefs.get("pages"):
        cmd += ["--pages",     str(int(prefs["pages"]))]
    if prefs.get("max_price"):
        cmd += ["--max-price", str(int(prefs["max_price"]))]
    if prefs.get("min_price"):
        cmd += ["--min-price", str(int(prefs["min_price"]))]
    if prefs.get("min_sqm"):
        cmd += ["--min-sqm",   str(int(prefs["min_sqm"]))]
    if prefs.get("max_sqm"):
        cmd += ["--max-sqm",   str(int(prefs["max_sqm"]))]
    if prefs.get("min_rooms"):
        cmd += ["--min-rooms", str(int(prefs["min_rooms"]))]
    if prefs.get("areas"):
        cmd += ["--areas", ",".join(prefs["areas"])]
    log_fh = open(BASE_DIR / "sale_fetch.log", "a")
    return subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=log_fh, stderr=log_fh)


def _sale_fetch_monitor(proc: subprocess.Popen) -> None:
    """Wait for fetch_listings.py to finish, then auto-rescore."""
    proc.wait()
    with _sale_fetch_lock:
        _sale_fetch_status["running"] = False
        if proc.returncode == 0:
            _sale_fetch_status["last_run"] = _time.strftime("%Y-%m-%dT%H:%M:%S")
            _sale_fetch_status["error"] = None
            try:
                _rescore_existing_sales_json()
                sale_path = DASHBOARD_DIR / "sales_latest.json"
                if sale_path.exists():
                    data = _json.loads(sale_path.read_text())
                    _sale_fetch_status["count"] = len(data)
            except Exception as exc:
                _sale_fetch_status["error"] = str(exc)
        else:
            _sale_fetch_status["error"] = f"exited with code {proc.returncode} — check sale_fetch.log"


def _start_ideal_sale_proc(prefs: dict) -> subprocess.Popen:
    cmd = [sys.executable, "-u", str(BASE_DIR / "fetch_idealista.py"), "--mode", "sale"]
    if prefs.get("pages"):      cmd += ["--pages",     str(int(prefs["pages"]))]
    if prefs.get("max_price"):  cmd += ["--max-rent",  str(int(prefs["max_price"]))]
    if prefs.get("min_sqm"):    cmd += ["--min-sqm",   str(int(prefs["min_sqm"]))]
    if prefs.get("min_rooms"):  cmd += ["--min-rooms", str(int(prefs["min_rooms"]))]
    log_fh = open(BASE_DIR / "idealista_sale_fetch.log", "a")
    return subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=log_fh, stderr=log_fh)


def _ideal_sale_monitor(proc: subprocess.Popen) -> None:
    proc.wait()
    with _ideal_sale_lock:
        _ideal_sale_status["running"] = False
        if proc.returncode == 0:
            _ideal_sale_status["last_run"] = _time.strftime("%Y-%m-%dT%H:%M:%S")
            _ideal_sale_status["error"] = None
            try:
                _rescore_existing_sales_json()
                sale_path = DASHBOARD_DIR / "sales_latest.json"
                if sale_path.exists():
                    data = _json.loads(sale_path.read_text())
                    _ideal_sale_status["count"] = len(
                        [l for l in data if l.get("source") == "idealista_sale"]
                    )
            except Exception as exc:
                _ideal_sale_status["error"] = str(exc)
        else:
            _ideal_sale_status["error"] = (
                f"exited with code {proc.returncode} — check idealista_sale_fetch.log"
            )


@app.route("/start-ideal-sale-fetch", methods=["POST"])
def start_ideal_sale_fetch():
    global _ideal_sale_proc
    with _ideal_sale_lock:
        if _ideal_sale_proc and _ideal_sale_proc.poll() is None:
            return jsonify({"ok": False, "error": "already running"}), 409
        body = request.get_json(silent=True) or {}
        prefs = _json.loads(SALE_PREFS_PATH.read_text()) if SALE_PREFS_PATH.exists() else {}
        prefs.update({k: v for k, v in body.items() if v})
        _ideal_sale_proc = _start_ideal_sale_proc(prefs)
        _ideal_sale_status.update({"running": True, "error": None})
        threading.Thread(target=_ideal_sale_monitor, args=(_ideal_sale_proc,),
                         daemon=True).start()
    return jsonify({"ok": True})


@app.route("/stop-ideal-sale-fetch", methods=["POST"])
def stop_ideal_sale_fetch():
    with _ideal_sale_lock:
        if _ideal_sale_proc and _ideal_sale_proc.poll() is None:
            _ideal_sale_proc.terminate()
            _ideal_sale_status["running"] = False
    return jsonify({"ok": True})


@app.route("/ideal-sale-fetch-status")
def get_ideal_sale_fetch_status():
    running = bool(_ideal_sale_proc and _ideal_sale_proc.poll() is None)
    return jsonify({**_ideal_sale_status, "running": running})


@app.route("/start-sale-fetch", methods=["POST"])
def start_sale_fetch():
    global _sale_proc
    with _sale_fetch_lock:
        if _sale_proc and _sale_proc.poll() is None:
            return jsonify({"error": "already running", "pid": _sale_proc.pid}), 409
        body = request.get_json(silent=True) or {}
        cities_raw = body.get("cities", "milano")
        if isinstance(cities_raw, str):
            cities = [c.strip() for c in cities_raw.replace(",", " ").split() if c.strip()]
        else:
            cities = list(cities_raw)
        prefs: dict = {"cities": cities or ["milano"], "pages": body.get("pages", 3)}
        for key in ("max_price", "min_price", "min_sqm", "max_sqm", "min_rooms"):
            if body.get(key):
                prefs[key] = body[key]
        if body.get("areas"):
            areas_raw = body["areas"]
            prefs["areas"] = list(areas_raw) if not isinstance(areas_raw, str) else \
                             [a.strip() for a in areas_raw.split(",") if a.strip()]
        _sale_proc = _start_sale_fetch_proc(prefs)
        _sale_fetch_status.update({"running": True, "error": None})
        threading.Thread(target=_sale_fetch_monitor, args=(_sale_proc,), daemon=True).start()
        return jsonify({"started": True, "pid": _sale_proc.pid})


@app.route("/stop-sale-fetch", methods=["POST"])
def stop_sale_fetch():
    global _sale_proc
    with _sale_fetch_lock:
        if _sale_proc and _sale_proc.poll() is None:
            _sale_proc.terminate()
            _sale_fetch_status["running"] = False
            return jsonify({"stopped": True, "pid": _sale_proc.pid})
    return jsonify({"stopped": False, "reason": "not running"})


@app.route("/sale-fetch-status")
def get_sale_fetch_status():
    running = _sale_proc is not None and _sale_proc.poll() is None
    return jsonify({**_sale_fetch_status, "running": running})


@app.route("/api/download-pois", methods=["POST"])
def download_pois():
    """Download all POIs for ?city= (default milano) in one bulk Overpass
    query → {city}_pois.json. After this lands, enrichment for that city
    skips per-listing Overpass calls entirely."""
    city = (request.args.get("city") or "milano").lower()
    try:
        from enrich_geo import download_city_pois
        pois = download_city_pois(city)
        counts = {k: len(v) for k, v in pois.items() if isinstance(v, list)}
        return jsonify({"ok": True, "city": city, **counts})
    except Exception as exc:
        return jsonify({"ok": False, "city": city, "error": str(exc)}), 500


@app.route("/api/pois-status", methods=["GET"])
def pois_status():
    """Return whether the city's POI file exists + its element counts.
    Without ?city= returns a summary for every supported city."""
    from enrich_geo import _pois_path, _CITY_BBOXES

    def _city_info(city: str) -> dict:
        path = _pois_path(city)
        if not path.exists():
            return {"city": city, "exists": False}
        try:
            data   = _json.loads(path.read_text())
            counts = {k: len(v) for k, v in data.items() if isinstance(v, list)}
            return {"city": city, "exists": True,
                    "downloaded_at": data.get("downloaded_at"), **counts}
        except Exception as exc:
            return {"city": city, "exists": False, "error": str(exc)}

    city = request.args.get("city")
    if city:
        return jsonify(_city_info(city.lower()))
    return jsonify({"cities": [_city_info(c) for c in _CITY_BBOXES]})


@app.route("/geo-enrich", methods=["POST"])
def start_geo_enrich():
    """
    Start background geo enrichment of existing listings.

    Body / query is optional. Recognised:
      ?city=roma     → enrich a single city's rentals (default: milano).
      Otherwise behaves identically to the legacy Milan-only endpoint.
    """
    city = (request.args.get("city") or
            (request.get_json(silent=True) or {}).get("city") or
            "milano").lower()
    if _geo_job(city, "rental").get("running"):
        return jsonify({"ok": False, "error": f"{city} rental enrichment already running"}), 409
    _clear_stale_queue_stop()
    t = threading.Thread(target=_geo_enrich_worker, args=(city,), daemon=True)
    t.start()
    return jsonify({"ok": True, "message": f"{city} rental enrichment started"})


@app.route("/geo-enrich", methods=["DELETE"])
def stop_geo_enrich():
    """
    Stop everything: the active worker, any pending sales worker, and the
    multi-city queue. Slots that are currently `queued` flip to `stopped`
    here so the dashboard reflects the change on the next poll without
    requiring a manual refresh — previously they sat at "Queued" forever.
    """
    _geo_stop.set()
    _geo_sale_stop.set()
    _geo_queue_stop.set()
    with _geo_queue_lock:
        cancelled = list(_geo_queue)
        _geo_queue.clear()
    # Flip queued + still-running rows immediately so the next /scanner-status
    # poll already shows the right thing. The worker's own `finally` block
    # will also overwrite its slot, but in the meantime the user sees a
    # responsive UI rather than "Queued" frozen for 10s+.
    now = _time.time()
    for c, k in cancelled:
        s = _geo_job(c, k)
        if s.get("state") == "queued":
            s.update({"state": "stopped", "running": False,
                      "phase": None, "phase_label": None,
                      "finished_at": now})
    for s in _geo_jobs.values():
        if s.get("running"):
            # Workers also mark themselves as stopped in their finally
            # block; pre-marking the phase here gives the user instant
            # "Stopping…" feedback while the chunk in flight finishes.
            s["phase"]       = "stopping"
            s["phase_label"] = "Stopping…"
    return jsonify({"ok": True})


# ── Multi-city orchestrator ──────────────────────────────────────────────────
def _geo_orchestrator_worker(jobs: list[tuple[str, str]]):
    """
    Sequentially drain `jobs` (list of (city, kind) tuples), running one
    worker at a time. Each job's progress is observable via
    /scanner-status. A DELETE /geo-enrich aborts both the current worker
    and the queue.

    Optimisation: jobs whose preview pending count is 0 are short-circuited
    to "done" immediately. The per-city worker would otherwise still run
    its end-of-job rescore + supabase push (10–30 s for a city the size of
    Milan), which is pure waste when nothing actually got enriched.
    """
    _geo_queue_stop.clear()
    with _geo_queue_lock:
        _geo_queue[:] = list(jobs)
        for city, kind in jobs:
            # Eagerly create a "queued" slot so the dashboard renders the
            # full queue immediately, before any worker has actually run.
            _geo_job_init(city, kind, state="queued")

    try:
        while True:
            with _geo_queue_lock:
                if _geo_queue_stop.is_set():
                    # User pressed Stop while items were still queued.
                    # Flip every queued slot to "stopped" so the dashboard
                    # immediately stops showing them as "Queued" (the
                    # previous behaviour required a manual refresh).
                    for c, k in _geo_queue:
                        s = _geo_job(c, k)
                        if s.get("state") == "queued":
                            s.update({"state": "stopped", "running": False,
                                      "phase": None, "phase_label": None,
                                      "finished_at": _time.time()})
                    _geo_queue.clear()
                    break
                if not _geo_queue:
                    break
                city, kind = _geo_queue.pop(0)

            # Skip jobs with zero pending listings — fast-path the slot
            # straight to "done" so the user sees a ✓ immediately and the
            # next job starts right away. We re-check the preview here
            # rather than trusting the cached count, since enrichment of a
            # previous job may have invalidated unrelated cache slots.
            preview = _count_pending_for(city, kind)
            if preview["count"] == 0 and not preview["stale"]:
                slot = _geo_job(city, kind)
                slot.update({
                    "state":       "done",
                    "running":     False,
                    "done":        0,
                    "total":       0,
                    "error":       None,
                    "started_at":  _time.time(),
                    "finished_at": _time.time(),
                })
                print(f"  [geo-orch] {city}:{kind} skipped (0 pending)")
                continue

            # Auto-download the city's POI dataset BEFORE running the
            # worker (only when missing). Without this the worker would
            # fall through to per-listing Overpass queries — 8 parallel
            # workers × hundreds of listings instantly trips Overpass's
            # 429 rate limit, and the whole pass stalls in retry loops.
            # One bulk query per city is the right granularity.
            #
            # Only do this once per city in this queue run (not per kind):
            # rentals + sales for the same city reuse the same file.
            try:
                from enrich_geo import _pois_path, download_city_pois
                if not _pois_path(city).exists():
                    cur_slot = _geo_job(city, kind)
                    _geo_set_phase(cur_slot, "polygon",
                                   f"Downloading {city} POI dataset (one-time)")
                    cur_slot["running"] = True
                    print(f"  [geo-orch] downloading {city} POIs (no local file)…")
                    download_city_pois(city)
            except Exception as exc:
                print(f"  [geo-orch] {city} POI bulk download failed: {exc} — "
                      f"falling back to per-listing Overpass (slow + rate-limited)")

            # Stop pressed during the preview / POI download: this job was
            # already popped off the queue, so the loop-top sweep won't
            # flip it — mark it here and let the loop top break out.
            if _geo_queue_stop.is_set():
                _geo_job(city, kind).update({
                    "state": "stopped", "running": False,
                    "phase": None, "phase_label": None,
                    "finished_at": _time.time(),
                })
                continue

            # The per-city worker also calls _geo_stop.clear() — but since
            # the orchestrator is the only producer here we don't need
            # any extra coordination.
            target = _geo_enrich_worker if kind == "rental" else _geo_enrich_sales_worker
            try:
                target(city)
            except Exception as exc:
                print(f"  [geo-orch] {city}:{kind} crashed: {exc}")
    finally:
        with _geo_queue_lock:
            _geo_queue.clear()


ACTIVE_ENRICH_CITIES = {"milano"}
ACTIVE_ENRICH_KINDS  = {"rental"}


@app.route("/geo-enrich-queue", methods=["POST"])
def start_geo_enrich_queue():
    """
    Start a sequential queue covering one or more (city, kind) jobs.

    Body (optional, all fields default sensibly):
      {
        "cities": ["milano", "roma", "napoli", "la_maddalena"],
        "kinds":  ["rental", "sale"]
      }

    Default = every active city × both kinds. Refuses to start a new
    queue while another is in progress; DELETE /geo-enrich cancels.
    """
    global _geo_orchestrator_thread
    if _geo_orchestrator_thread and _geo_orchestrator_thread.is_alive():
        return jsonify({"ok": False, "error": "queue already running"}), 409

    body  = request.get_json(silent=True) or {}
    cities = body.get("cities") or ["milano", "roma", "napoli", "la_maddalena"]
    kinds  = body.get("kinds")  or ["rental", "sale"]
    # Scope is Milan rentals (2026-10-14). Pages open in a browser queue
    # this automatically; other cities/sales were re-geocoded on every page
    # load (with Milan-only geocoding checks). {"all": true} overrides.
    if not body.get("all"):
        cities = [c for c in cities if c in ACTIVE_ENRICH_CITIES]
        kinds  = [k for k in kinds if k in ACTIVE_ENRICH_KINDS]
    jobs   = [(c, k) for c in cities for k in kinds]
    if not jobs:
        return jsonify({"ok": True, "queued": []})

    _geo_orchestrator_thread = threading.Thread(
        target=_geo_orchestrator_worker, args=(jobs,), daemon=True)
    _geo_orchestrator_thread.start()
    return jsonify({"ok": True, "queued": [{"city": c, "kind": k} for c, k in jobs]})


@app.route("/cache-stats")
def cache_stats():
    """Return enrichment cache statistics."""
    try:
        import enrichment_cache as _ecache
        _ecache.load()
        return jsonify(_ecache.stats())
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/apply-omi", methods=["POST"])
def apply_omi_now():
    """
    Apply OMI polygon fields (omi_loc_mid etc.) to all listings that have
    coordinates but are missing polygon data, then rescore and save.
    Fast — no network calls, pure in-memory polygon lookup.
    """
    if _geo_status.get("running"):
        return jsonify({"ok": False, "error": "Geo enrichment is running — wait for it to finish"}), 409
    try:
        import enrichment_cache as _ecache
        import scoring as _scoring
        rent_path = DASHBOARD_DIR / "rentals_latest.json"
        if not rent_path.exists():
            _load_env()
            from supabase_sync import hydrate_local_json
            if not hydrate_local_json(rent_path, "rental"):
                return jsonify({"ok": False, "error": "rentals_latest.json not found and Supabase hydrate failed"}), 404
        data = _json.loads(rent_path.read_text())
        _ecache.load()
        updated = _apply_omi_polygon(data, _ecache)
        scored  = _scoring.score_all(data)
        from explain import explain_all
        explain_all(scored)
        clean   = [{k: v for k, v in l.items() if k != "omi"} for l in scored]
        from dashboard_io import write_snapshot
        write_snapshot(rent_path, clean)
        try:
            from supabase_sync import push_local_json
            push_local_json(rent_path, "rental")
        except Exception as exc:
            print(f"[apply-omi] supabase push failed: {exc}")
        return jsonify({"ok": True, "updated": updated, "total": len(clean)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# Run POST /cache-clear once after deploying omi_lookup to force re-enrichment
# with polygon-matched zones.  Old cache entries have stale keyword-based OMI fields.
@app.route("/cache-clear", methods=["POST"])
def cache_clear():
    """Delete enriched_cache.json and reset the in-memory cache."""
    if _geo_status.get("running"):
        return jsonify({"ok": False, "error": "Geo enrichment is running — stop it first"}), 409
    try:
        import enrichment_cache as _ecache
        _ecache.clear()
        return jsonify({"ok": True, "message": "Cache cleared"})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/email-config", methods=["GET"])
def get_email_config():
    from email_digest import load_config
    cfg = load_config()
    safe = {k: v for k, v in cfg.items() if k != "smtp_pass"}
    safe["smtp_pass"] = "••••••••" if cfg.get("smtp_pass") else ""
    return jsonify(safe)


@app.route("/email-config", methods=["POST"])
def set_email_config():
    from email_digest import load_config, save_config
    body = request.get_json(silent=True) or {}
    cfg  = load_config()
    for key in ("enabled", "smtp_host", "smtp_port", "smtp_user", "to_addrs",
                "digest_hour"):
        if key in body:
            cfg[key] = body[key]
    # Only overwrite password if a real value was sent (not the masked placeholder)
    if body.get("smtp_pass") and body["smtp_pass"] != "••••••••":
        cfg["smtp_pass"] = body["smtp_pass"]
    if "filters" in body:
        cfg["filters"] = {**cfg.get("filters", {}), **body["filters"]}
    save_config(cfg)
    return jsonify({"saved": True})


@app.route("/send-digest-now", methods=["POST"])
def send_digest_now():
    """Immediately send the digest using the current rentals file + email config."""
    from email_digest import load_config, send_digest
    cfg       = load_config()
    rent_path = DASHBOARD_DIR / "rentals_latest.json"
    if not rent_path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(rent_path, "rental"):
            return jsonify({"error": "No rentals data yet"}), 404
    try:
        listings = _json.loads(rent_path.read_text())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    # Override enabled flag so test send always fires
    test_cfg           = dict(cfg)
    test_cfg["enabled"] = True
    try:
        send_digest(listings, test_cfg)
        return jsonify({"sent": True, "count": len(listings)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/zone-mappings")
def zone_mappings_page():
    return send_file(DASHBOARD_DIR / "mappings.html")


# ── Custom OMI zone-mapping endpoints ─────────────────────────────────────────

CUSTOM_MAPPINGS_PATH = BASE_DIR / "custom_omi_mappings.json"
AREA_SETTINGS_PATH   = BASE_DIR / "area_settings.json"

# All 43 official OMI zones for Milan (2° sem 2025) with rmin/rmax for the
# dropdown — keyed by zone code, grouped by OMI fascia (B/C/D/E).
_OMI_OFFICIAL_ZONES = {
    "B12": {"fascia_label": "Centrale",    "desc": "Duomo, Sanbabila, Montenapoleone, Missori",              "fascia": "A", "rmin": 25.0, "rmax": 35.0},
    "B13": {"fascia_label": "Centrale",    "desc": "Università Statale, San Lorenzo",                        "fascia": "A", "rmin": 19.0, "rmax": 26.0},
    "B15": {"fascia_label": "Centrale",    "desc": "Brera",                                                  "fascia": "A", "rmin": 26.0, "rmax": 35.0},
    "B16": {"fascia_label": "Centrale",    "desc": "Sant'Ambrogio, Cadorna, Via Dante",                      "fascia": "A", "rmin": 22.0, "rmax": 28.5},
    "B17": {"fascia_label": "Centrale",    "desc": "Parco Sempione, Arco della Pace, Corso Magenta",         "fascia": "A", "rmin": 17.5, "rmax": 26.5},
    "B18": {"fascia_label": "Centrale",    "desc": "Turati, Moscova, Corso Venezia",                         "fascia": "A", "rmin": 21.5, "rmax": 29.0},
    "B19": {"fascia_label": "Centrale",    "desc": "Venezia, Porta Vittoria, Porta Romana",                  "fascia": "A", "rmin": 19.0, "rmax": 27.0},
    "B20": {"fascia_label": "Centrale",    "desc": "Porta Vigentina, Porta Romana (outer)",                  "fascia": "A", "rmin": 17.0, "rmax": 22.0},
    "B21": {"fascia_label": "Centrale",    "desc": "Porta Ticinese, Porta Genova, Via San Vittore",          "fascia": "A", "rmin": 15.0, "rmax": 22.0},
    "C12": {"fascia_label": "Semicentrale","desc": "Pisani, Buenos Aires, Regina Giovanna",                  "fascia": "A", "rmin": 16.0, "rmax": 23.5},
    "C13": {"fascia_label": "Semicentrale","desc": "City Life",                                              "fascia": "A", "rmin": 28.0, "rmax": 40.0},
    "C14": {"fascia_label": "Semicentrale","desc": "Porta Nuova",                                            "fascia": "A", "rmin": 16.0, "rmax": 24.0},
    "C15": {"fascia_label": "Semicentrale","desc": "Stazione Centrale, Viale Stelvio",                       "fascia": "A", "rmin": 13.5, "rmax": 19.0},
    "C16": {"fascia_label": "Semicentrale","desc": "Cenisio, Farini, Sarpi",                                 "fascia": "A", "rmin": 13.5, "rmax": 18.0},
    "C17": {"fascia_label": "Semicentrale","desc": "Sempione, Pagano, Washington",                           "fascia": "A", "rmin": 16.0, "rmax": 18.5},
    "C18": {"fascia_label": "Semicentrale","desc": "Solari, Porta Genova, Ascanio Sforza",                   "fascia": "A", "rmin": 15.0, "rmax": 20.0},
    "C19": {"fascia_label": "Semicentrale","desc": "Tabacchi, Sarfatti, Crema (near Città Studi/Bocconi)",   "fascia": "B", "rmin": 13.5, "rmax": 21.0},
    "C20": {"fascia_label": "Semicentrale","desc": "Libia, XXII Marzo, Indipendenza (Porta Vittoria outer)", "fascia": "B", "rmin": 11.5, "rmax": 18.5},
    "D10": {"fascia_label": "Periferica",  "desc": "Parco Lambro, Feltre, Udine",                            "fascia": "B", "rmin": 11.0, "rmax": 15.5},
    "D12": {"fascia_label": "Periferica",  "desc": "Piola, Argonne, Corsica",                                "fascia": "B", "rmin": 12.0, "rmax": 15.5},
    "D13": {"fascia_label": "Periferica",  "desc": "Lambrate, Rubattino, Rombon",                            "fascia": "B", "rmin": 12.0, "rmax": 17.0},
    "D16": {"fascia_label": "Periferica",  "desc": "Tito Livio, Tertulliano, Longanesi, Ortomercato",        "fascia": "C", "rmin": 11.0, "rmax": 15.0},
    "D18": {"fascia_label": "Periferica",  "desc": "Marocchetti, Vigentino, Chiesa Rossa",                   "fascia": "C", "rmin": 11.0, "rmax": 15.0},
    "D20": {"fascia_label": "Periferica",  "desc": "Ortles, Spadolini, Bazzi",                               "fascia": "B", "rmin": 10.5, "rmax": 15.0},
    "D21": {"fascia_label": "Periferica",  "desc": "Barona, Famagosta, Faenza",                              "fascia": "C", "rmin": 10.5, "rmax": 15.0},
    "D24": {"fascia_label": "Periferica",  "desc": "Segesta, Aretusa, Vespri Siciliani (San Siro area)",     "fascia": "B", "rmin": 12.5, "rmax": 16.0},
    "D25": {"fascia_label": "Periferica",  "desc": "Lorenteggio, Inganni, Bisceglie, San Carlo B.",          "fascia": "C", "rmin": 10.5, "rmax": 14.0},
    "D28": {"fascia_label": "Periferica",  "desc": "Ippodromo, Caprilli, Monte Stella",                      "fascia": "B", "rmin": 11.5, "rmax": 15.5},
    "D31": {"fascia_label": "Periferica",  "desc": "Bovisa, Bausan, Imbonati",                               "fascia": "B", "rmin": 10.5, "rmax": 14.5},
    "D32": {"fascia_label": "Periferica",  "desc": "Bovisasca, Affori, P. Rossi, Comasina",                  "fascia": "B", "rmin":  9.5, "rmax": 12.0},
    "D33": {"fascia_label": "Periferica",  "desc": "Niguarda, Bignami, Parco Nord",                          "fascia": "B", "rmin": 11.0, "rmax": 14.5},
    "D34": {"fascia_label": "Periferica",  "desc": "Sarca, Bicocca",                                         "fascia": "B", "rmin": 11.0, "rmax": 15.0},
    "D35": {"fascia_label": "Periferica",  "desc": "Monza, Crescenzago, Gorla, Quartiere Adriano",           "fascia": "B", "rmin":  9.0, "rmax": 14.0},
    "D36": {"fascia_label": "Periferica",  "desc": "Maggiolina, Parco Trotter, Leoncavallo",                 "fascia": "B", "rmin":  9.5, "rmax": 14.0},
    "D37": {"fascia_label": "Periferica",  "desc": "Forlanini, Mecenate, Ponte Lambro",                      "fascia": "C", "rmin": 12.0, "rmax": 15.0},
    "D38": {"fascia_label": "Periferica",  "desc": "Santa Giulia, Rogoredo",                                 "fascia": "C", "rmin": 11.0, "rmax": 14.0},
    "D39": {"fascia_label": "Periferica",  "desc": "Cascina Merlata, Expo",                                  "fascia": "C", "rmin": 14.0, "rmax": 21.0},
    "D40": {"fascia_label": "Periferica",  "desc": "Musocco, Certosa",                                       "fascia": "C", "rmin": 10.0, "rmax": 14.5},
    "E5":  {"fascia_label": "Suburbana",   "desc": "Baggio, Q. Romano, Muggiano",                            "fascia": "C", "rmin":  9.0, "rmax": 11.8},
    "E6":  {"fascia_label": "Suburbana",   "desc": "Gallaratese, Lampugnano, P. Trenno, Bonola",             "fascia": "C", "rmin": 10.0, "rmax": 14.0},
    "E7":  {"fascia_label": "Suburbana",   "desc": "Missaglia, Gratosoglio",                                 "fascia": "C", "rmin":  6.5, "rmax": 10.0},
    "E8":  {"fascia_label": "Suburbana",   "desc": "Quarto Oggiaro, Sacco",                                  "fascia": "C", "rmin":  7.5, "rmax": 10.0},
    "R2":  {"fascia_label": "Rurale",      "desc": "Ronchetto, Chiaravalle, Ripamonti",                      "fascia": "C", "rmin":  9.0, "rmax": 13.0},
}


def _rescore_with_new_mappings():
    """Reload fetch_rentals match_omi cache + rescore all listings."""
    import importlib
    import fetch_rentals as _fr
    # Invalidate the in-memory cache so next call re-reads the file
    _fr._custom_map_cache = None
    _fr._custom_map_mtime = 0.0

    rent_path = DASHBOARD_DIR / "rentals_latest.json"
    if not rent_path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(rent_path, "rental"):
            return 0
    data = _json.loads(rent_path.read_text())
    if not data:
        return 0

    # Re-match OMI for every listing and rebuild the omi dict
    for l in data:
        nb  = l.get("neighbourhood") or ""
        omi = _fr.match_omi(nb)
        l["omi"] = {
            "zone":   omi["zone"],
            "fascia": omi["fascia"],
            "rmin":   omi["rmin"],
            "rmax":   omi["rmax"],
        }

    import scoring as _scoring
    scored = _scoring.score_all(data)
    from explain import explain_all
    explain_all(scored)
    clean  = [{k: v for k, v in l.items() if k != "omi"} for l in scored]
    from dashboard_io import write_snapshot
    write_snapshot(rent_path, clean)
    try:
        from supabase_sync import push_local_json
        push_local_json(rent_path, "rental")
    except Exception as exc:
        print(f"[rescore-mappings] supabase push failed: {exc}")
    return len(clean)


def _load_area_settings() -> dict:
    if AREA_SETTINGS_PATH.exists():
        try:
            data = _json.loads(AREA_SETTINGS_PATH.read_text())
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    legacy = {}
    if CUSTOM_MAPPINGS_PATH.exists():
        try:
            legacy_raw = _json.loads(CUSTOM_MAPPINGS_PATH.read_text())
            for nb, entry in legacy_raw.items():
                if not isinstance(entry, dict):
                    continue
                zone_code = entry.get("zone_code")
                legacy[nb] = {
                    "omi_zones": [zone_code] if zone_code else [],
                    "zone_code": zone_code,
                    "fascia": entry.get("fascia"),
                    "rmin": entry.get("rmin"),
                    "rmax": entry.get("rmax"),
                }
        except Exception:
            pass

    return {"city": "milano", "mappings": legacy}


def _save_area_settings(settings: dict) -> None:
    AREA_SETTINGS_PATH.write_text(_json.dumps(settings, ensure_ascii=False, indent=2))


def _to_url_slug(name: str) -> str:
    """Delegate to fetch_rentals.to_url_slug (imported lazily to keep startup lean)."""
    from fetch_rentals import to_url_slug as _fr_slug
    return _fr_slug(name)


def _area_settings_path(city: str) -> Path:
    """Per-city path. Milan reads/writes the legacy un-prefixed file so the
    existing scan_prefs.json sync chain keeps working."""
    if city == "milano":
        return AREA_SETTINGS_PATH
    return BASE_DIR / f"area_settings_{city}.json"


def _load_area_settings_v2(city: str = "milano") -> dict:
    """Load the new-format area settings (list of areas with active flag).

    Supports both file shapes for the macro-area redesign transition:
      • Legacy:  {"areas": [{"id", "name", "active"}, ...]}
      • New:     {"active_areas": ["macro-slug-1", "macro-slug-2", ...]}

    Legacy is surfaced as-is. New is translated back into the legacy
    {"areas": [...]} shape on the wire so downstream consumers (drawer
    multi-select, scan_prefs sync, scanner status badge) keep working
    without changes. The display name comes from prettify_slug().

    Falls back to migrating active areas from scan_prefs.json if the
    Milan file is missing; non-Milan cities just return an empty list
    when their per-city file doesn't exist yet.
    """
    path = _area_settings_path(city)
    if path.exists():
        try:
            data = _json.loads(path.read_text())
            if isinstance(data, dict):
                # New format wins when both keys are present.
                if isinstance(data.get("active_areas"), list):
                    try:
                        from area_slug_mapper import prettify_slug as _pretty
                    except Exception:
                        _pretty = lambda s: s
                    areas = [
                        {"id": slug, "name": _pretty(slug), "active": True}
                        for slug in data["active_areas"]
                        if isinstance(slug, str) and slug
                    ]
                    return {
                        "areas":       areas,
                        "active_areas": data["active_areas"],
                        "last_saved":  data.get("last_saved"),
                        "city":        city,
                    }
                if "areas" in data:
                    return data
        except Exception:
            pass
    # Migrate: seed from scan_prefs.json areas — Milan only (the legacy
    # prefs file never knew about other cities).
    areas = []
    if city == "milano" and SCAN_PREFS_PATH.exists():
        try:
            prefs = _json.loads(SCAN_PREFS_PATH.read_text())
            for name in (prefs.get("areas") or []):
                name = name.strip()
                if name:
                    areas.append({"id": _to_url_slug(name), "name": name, "active": True})
        except Exception:
            pass
    return {"areas": areas, "last_saved": None, "city": city}


@app.route("/area-settings", methods=["GET"])
def get_area_settings_v2():
    """Return the new-format area settings for ?city= (defaults to milano)."""
    city = (request.args.get("city") or "milano").lower()
    return jsonify(_load_area_settings_v2(city))


# ── Macro-area Settings redesign ─────────────────────────────────────────────
# The dashboard reads /api/slug-mapping once on startup to build the macro-
# area card grid, then POSTs /api/save-areas with the active macro slugs.
# Both endpoints are localhost-only because they mutate scan configuration.

@app.route("/api/slug-mapping", methods=["GET"])
def api_slug_mapping():
    """Return the full area_slug_mapping.json. Cached client-side; the
    file is small (~10 KB) so we just serve it verbatim."""
    path = BASE_DIR / "area_slug_mapping.json"
    if not path.exists():
        return jsonify({}), 200
    try:
        return jsonify(_json.loads(path.read_text()))
    except Exception as exc:
        return jsonify({"error": f"could not load mapping: {exc}"}), 500


@app.route("/api/save-areas", methods=["POST"])
def api_save_areas():
    """Save macro slugs the user toggled on in the Settings card.

    Body: {"city": "milano", "areas": ["centro", "navigli", ...]}
    Writes area_settings_{city}.json with the new shape:
      {"active_areas": [...], "last_saved": ISO, "city": ...}
    For Milan, also syncs scan_prefs.json["areas"] so the scan daemon
    picks up the new selection without reading area_settings directly.
    """
    from datetime import datetime as _dt
    body  = request.get_json(force=True, silent=True) or {}
    city  = (body.get("city") or "milano").lower()
    areas = body.get("areas")
    if not isinstance(areas, list):
        return jsonify({"error": "areas must be a list of slug strings"}), 400
    if city not in ("milano", "roma", "napoli", "la_maddalena"):
        return jsonify({"error": f"unknown city: {city}"}), 400

    # Deduplicate + sanitise + drop empties — the scanner can crash on
    # a stray non-string slipping through from a client bug.
    cleaned: list[str] = []
    seen: set = set()
    for s in areas:
        if not isinstance(s, str):
            continue
        s = s.strip()
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)

    settings = {
        "active_areas": cleaned,
        "last_saved":   _dt.now().isoformat(timespec="seconds"),
        "city":         city,
    }
    path = _area_settings_path(city)
    path.write_text(_json.dumps(settings, ensure_ascii=False, indent=2))

    # Sync scan_prefs.json — Milan-only side channel that the existing
    # scan daemon already reads. Storing macro slugs there is safe
    # because fetch_rentals' _load_active_areas + normalise_active_areas
    # accept both display names and macro slugs.
    if city == "milano":
        try:
            prefs = _json.loads(SCAN_PREFS_PATH.read_text())
        except Exception:
            prefs = {}
        prefs["areas"] = cleaned
        SCAN_PREFS_PATH.write_text(_json.dumps(prefs, indent=2))

    return jsonify({"ok": True, "city": city, "count": len(cleaned)})


# ── User-archive a listing (View-button helper) ─────────────────────────────
# Flips `is_stale=true` + `excluded=true` on a single row, both in the
# local JSON snapshot (under the same flock the scanners use) and in
# Supabase. Wired to the floating "Was this listing not available?" banner
# the dashboard shows when the user clicks the View link.

@app.route("/api/archive-listing", methods=["POST"])
def api_archive_listing():
    body = request.get_json(force=True, silent=True) or {}
    lid  = str(body.get("listing_id") or "").strip()
    listing_type = (body.get("listing_type") or "rental").strip().lower()
    reason = (body.get("reason") or "User-archived via dashboard banner").strip()
    if not lid:
        return jsonify({"error": "listing_id required"}), 400
    if listing_type not in ("rental", "sale"):
        return jsonify({"error": "listing_type must be rental or sale"}), 400

    updates = {
        "is_stale":        True,
        "excluded":        True,
        "excluded_reason": reason,
    }

    # ── 1. Local JSON snapshot — match across the small set of files
    # the scanners write. Use the same flock that write_output uses.
    import fcntl
    candidates = []
    if listing_type == "rental":
        candidates = [
            data_dir.listings_path("milano", "rental"),
            DASHBOARD_DIR / "rentals_latest.json",
        ]
    else:
        candidates = [
            data_dir.listings_path("milano", "sale"),
            DASHBOARD_DIR / "sales_latest.json",
        ]
    local_hit = False
    for p in candidates:
        if not p.exists():
            continue
        lock_path = p.with_suffix(p.suffix + ".lock")
        lock_fh   = open(lock_path, "w")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                rows = _json.loads(p.read_text())
            except Exception:
                continue
            changed = False
            for row in rows:
                if str(row.get("id", "")) == lid:
                    for k, v in updates.items():
                        if row.get(k) != v:
                            row[k] = v
                            changed = True
                    break
            if changed:
                from dashboard_io import write_snapshot
                tmp = p.with_suffix(".tmp")
                clean = [{k: v for k, v in r.items() if k != "omi"} for r in rows]
                write_snapshot(tmp, clean)
                tmp.replace(p)
                local_hit = True
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            lock_fh.close()

    # ── 2. Supabase — PATCH the same row. Quiet failure when creds
    # aren't configured (local update still landed).
    import os as _os
    supabase_err = None
    base = (_os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key  = _os.environ.get("SUPABASE_SERVICE_KEY")
    if base and key:
        try:
            import urllib.request as _ur
            import urllib.parse as _up
            url = f"{base}/rest/v1/listings?id=eq.{_up.quote(lid)}"
            data = _json.dumps(updates).encode("utf-8")
            req = _ur.Request(url, data=data, method="PATCH", headers={
                "apikey":        key,
                "Authorization": f"Bearer {key}",
                "Content-Type":  "application/json",
                "Prefer":        "return=minimal",
            })
            with _ur.urlopen(req, timeout=15) as resp:
                if resp.status not in (200, 204):
                    supabase_err = f"HTTP {resp.status}"
        except Exception as exc:
            supabase_err = f"{type(exc).__name__}: {exc}"

    out = {"ok": True, "listing_id": lid, "local_updated": local_hit}
    if supabase_err:
        out["supabase_error"] = supabase_err
    return jsonify(out)


@app.route("/area-settings", methods=["POST"])
def save_area_settings_v2():
    """Save per-city area settings. Body: {areas: [...]} + optional ?city=."""
    from datetime import datetime as _dt
    body  = request.get_json(force=True, silent=True) or {}
    city  = (request.args.get("city") or body.get("city") or "milano").lower()
    areas = body.get("areas")
    if not isinstance(areas, list):
        return jsonify({"error": "areas must be a list"}), 400

    settings = {
        "areas": areas,
        "last_saved": _dt.now().isoformat(timespec="seconds"),
        "city": city,
    }
    path = _area_settings_path(city)
    path.write_text(_json.dumps(settings, ensure_ascii=False, indent=2))

    # Milan-only: keep the legacy scan_prefs.json in sync so the existing
    # daemon auto-start still picks up the right areas without code changes.
    # Other cities use the per-city area file directly (fetch_rentals reads
    # area_settings_{city}.json before falling back to scan_prefs).
    if city == "milano":
        active_names = [a["name"] for a in areas if isinstance(a, dict) and a.get("active")]
        try:
            prefs = _json.loads(SCAN_PREFS_PATH.read_text())
        except Exception:
            prefs = {}
        prefs["areas"] = active_names
        SCAN_PREFS_PATH.write_text(_json.dumps(prefs, indent=2))

    active_count = sum(1 for a in areas if isinstance(a, dict) and a.get("active"))
    return jsonify({"saved": True, "city": city, "active_count": active_count})


def _normalize_settings_entry(zone_codes: list[str]) -> dict | None:
    valid_codes = []
    for code in zone_codes:
        code = str(code).upper().strip()
        if not code:
            continue
        if code not in _OMI_OFFICIAL_ZONES:
            raise ValueError(f"Unknown zone code: {code}")
        if code not in valid_codes:
            valid_codes.append(code)
    if not valid_codes:
        return None

    primary = valid_codes[0]
    z = _OMI_OFFICIAL_ZONES[primary]
    return {
        "omi_zones": valid_codes,
        "zone_code": primary,
        "fascia": z["fascia"],
        "rmin": z["rmin"],
        "rmax": z["rmax"],
    }


def _write_legacy_custom_mappings(area_settings: dict) -> None:
    legacy = {}
    for nb, entry in (area_settings.get("mappings") or {}).items():
        if not isinstance(entry, dict):
            continue
        zone_code = entry.get("zone_code")
        if not zone_code:
            continue
        legacy[nb] = {
            "zone_code": zone_code,
            "fascia": entry.get("fascia"),
            "rmin": entry.get("rmin"),
            "rmax": entry.get("rmax"),
        }
    CUSTOM_MAPPINGS_PATH.write_text(_json.dumps(legacy, ensure_ascii=False, indent=2))


@app.route("/api/unmatched")
def api_unmatched():
    """Return neighbourhoods that fall back to the city-average OMI zone."""
    import fetch_rentals as _fr

    rent_path = DASHBOARD_DIR / "rentals_latest.json"
    if not rent_path.exists():
        return jsonify({"unmatched": [], "zones": _OMI_OFFICIAL_ZONES})

    data = _json.loads(rent_path.read_text())
    custom = _fr._load_custom_mappings()

    counts: dict = {}
    for l in data:
        nb  = (l.get("neighbourhood") or "").strip()
        omi = _fr.match_omi(nb)
        if omi.get("zone") == "city average":
            counts[nb] = counts.get(nb, 0) + 1

    unmatched = [
        {
            "neighbourhood": nb,
            "count":         cnt,
            "assigned":      custom.get(nb.lower(), None),
        }
        for nb, cnt in sorted(counts.items(), key=lambda x: -x[1])
    ]
    return jsonify({"unmatched": unmatched, "zones": _OMI_OFFICIAL_ZONES})


@app.route("/api/immobiliare-zones")
def api_immobiliare_zones():
    """
    Return the list of distinct Immobiliare.it neighbourhood names that appear
    in rentals_latest.json for the given city (default: milano).
    Used by the Settings tab to let the user map areas → OMI zones.

    Query params:
      city   — city key (default: milano)
    """
    city = (request.args.get("city") or "milano").lower()
    rent_path = DASHBOARD_DIR / "rentals_latest.json"
    areas: list[str] = []
    if rent_path.exists():
        try:
            data = _json.loads(rent_path.read_text())
            seen: set[str] = set()
            for l in data:
                if (l.get("city_key") or "milano") == city:
                    nb = (l.get("neighbourhood") or "").strip()
                    if nb and nb not in seen:
                        seen.add(nb)
                        areas.append(nb)
            areas.sort(key=str.lower)
        except Exception:
            pass
    # Also return known OMI zones so the UI can offer them as targets
    try:
        import omi_lookup as _omi
        omi_zones = [
            {
                "code":    code,
                "fascia":  info.get("fascia", "?"),
                "descr":   info.get("descr", ""),
                "loc_mid": info.get("loc_mid"),
            }
            for code, info in sorted(_omi.ZONES.items())
            if info.get("loc_mid") is not None
        ]
    except Exception:
        omi_zones = []
    return jsonify({"city": city, "areas": areas, "omi_zones": omi_zones})


@app.route("/api/mappings", methods=["GET"])
def get_mappings():
    """Return all current area settings and OMI mappings."""
    return jsonify(_load_area_settings())


@app.route("/api/mappings", methods=["POST"])
def save_mappings():
    """
    Merge posted area settings into area_settings.json and mirror the primary
    zone selection into the legacy custom mappings file used by match_omi().
    Triggers a full rescore immediately.
    """
    body = request.get_json(force=True, silent=True) or {}
    updates = body.get("mappings", {})
    settings = _load_area_settings()
    existing = settings.get("mappings") or {}

    changed = 0
    for nb_raw, value in updates.items():
        nb = nb_raw.strip().lower()
        if not nb:
            continue
        if value is None:
            if nb in existing:
                del existing[nb]
                changed += 1
            continue

        zone_codes = value.get("omi_zones") if isinstance(value, dict) else value
        if not isinstance(zone_codes, list):
            zone_codes = [zone_codes]
        try:
            normalized = _normalize_settings_entry(zone_codes)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if normalized is None:
            if nb in existing:
                del existing[nb]
                changed += 1
            continue

        if existing.get(nb) != normalized:
            existing[nb] = normalized
            changed += 1

    settings["city"] = (body.get("city") or settings.get("city") or "milano").lower()
    settings["mappings"] = existing
    _save_area_settings(settings)
    _write_legacy_custom_mappings(settings)

    # Rescore
    n = _rescore_with_new_mappings()
    return jsonify({"saved": changed, "rescored": n})


@app.route("/api/mappings", methods=["DELETE"])
def delete_mapping():
    """Remove a single mapping by neighbourhood name."""
    nb = (request.args.get("nb") or "").strip().lower()
    if not nb:
        return jsonify({"error": "nb param required"}), 400
    settings = _load_area_settings()
    existing = settings.get("mappings") or {}
    if nb in existing:
        del existing[nb]
        settings["mappings"] = existing
        _save_area_settings(settings)
        _write_legacy_custom_mappings(settings)
        _rescore_with_new_mappings()
        return jsonify({"deleted": nb})
    return jsonify({"error": "not found"}), 404


_SCORING_SETTINGS_PATH = BASE_DIR / "scoring_settings.json"

def _load_scoring_settings() -> dict:
    try:
        with open(_SCORING_SETTINGS_PATH) as f:
            return _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError):
        return {}


@app.route("/api/scoring-settings", methods=["GET"])
def get_scoring_settings():
    return jsonify(_load_scoring_settings())


@app.route("/api/scoring-settings", methods=["POST"])
def save_scoring_settings():
    data = request.get_json(silent=True) or {}
    if not data:
        return jsonify({"error": "empty body"}), 400
    existing = _load_scoring_settings()
    existing.update(data)
    try:
        with open(_SCORING_SETTINGS_PATH, "w") as f:
            _json.dump(existing, f, indent=2)
        return jsonify({"ok": True, "saved": list(data.keys())})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/rescore", methods=["POST"])
def api_rescore():
    """Re-run scoring + explain on a city's rentals (default Milan), then
    push to Supabase. Called by the settings panel after saving thresholds.

    Was hard-wired to the legacy rentals_latest.json, so saved thresholds
    never reached the per-city file the dashboard actually reads. Uses the
    enrichment worker's locked read-merge-rescore-write (_flush_geo)."""
    city = (request.args.get("city")
            or (request.get_json(silent=True) or {}).get("city")
            or "milano").lower()
    rent_path = _resolve_city_path(city, "rental")
    if not rent_path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(rent_path, "rental"):
            return jsonify({"error": f"{rent_path.name} not found and Supabase hydrate failed"}), 404
    try:
        import scoring as _scoring
        data = _json.loads(rent_path.read_text())
        _flush_geo(data, rent_path, _scoring)
        _invalidate_pending_cache(city, "rental")
        # Push fresh scores back to Supabase so the deployed dashboard
        # reflects them on next reload. Quiet failure if creds missing.
        try:
            from supabase_sync import push_local_json
            push_local_json(rent_path, "rental")
        except Exception as exc:
            print(f"[rescore] supabase push failed: {exc}")
        return jsonify({"ok": True, "count": len(data), "city": city})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/rescore-sales", methods=["POST"])
def api_rescore_sales():
    """Re-run scoring + explain on the current sales_latest.json in-process."""
    global _DQ_SALE_CACHE
    sale_path = DASHBOARD_DIR / "sales_latest.json"
    if not sale_path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(sale_path, "sale"):
            return jsonify({"error": "sales_latest.json not found and Supabase hydrate failed"}), 404
    try:
        from scoring import score_all_sales, _load_settings
        from explain import explain_all_sales
        with open(sale_path) as f:
            listings = _json.load(f)
        settings = _load_settings()
        scored   = score_all_sales(listings, settings)
        explain_all_sales(scored)
        with open(sale_path, "w") as f:
            _json.dump(scored, f, indent=2)
        try:
            from supabase_sync import push_local_json
            push_local_json(sale_path, "sale")
        except Exception as exc:
            print(f"[rescore-sales] supabase push failed: {exc}")
        _DQ_SALE_CACHE = None  # invalidate DQ cache
        return jsonify({"ok": True, "count": len(scored)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/geo-enrich-sales", methods=["POST"])
def start_geo_enrich_sales():
    """Start background geo enrichment of existing sale listings (one city)."""
    city = (request.args.get("city") or
            (request.get_json(silent=True) or {}).get("city") or
            "milano").lower()
    if _geo_job(city, "sale").get("running"):
        return jsonify({"ok": False, "error": f"{city} sale enrichment already running"}), 409
    _clear_stale_queue_stop()
    t = threading.Thread(target=_geo_enrich_sales_worker, args=(city,), daemon=True)
    t.start()
    return jsonify({"ok": True, "message": f"{city} sale enrichment started"})


@app.route("/geo-enrich-sales", methods=["DELETE"])
def stop_geo_enrich_sales():
    """Alias for DELETE /geo-enrich — stops everything for symmetry with
    the legacy POST /geo-enrich-sales endpoint."""
    return stop_geo_enrich()


@app.route("/fetch", methods=["POST"])
def run_fetch():
    global _fetch_running

    with _fetch_lock:
        if _fetch_running:
            return jsonify({"error": "A fetch is already running"}), 409

    body   = request.get_json(silent=True) or {}
    cities = [c for c in body.get("cities", []) if c]
    pages  = body.get("pages")

    # Build subprocess command
    cmd = [sys.executable, "-u", str(SCRIPT)]
    if cities:
        cmd += ["--cities"] + cities
    if pages:
        cmd += ["--pages", str(int(pages))]
    for flag, key in [
        ("--max-price", "max_price"),
        ("--min-price", "min_price"),
        ("--min-sqm",   "min_sqm"),
        ("--max-sqm",   "max_sqm"),
        ("--min-rooms", "min_rooms"),
    ]:
        val = body.get(key)
        if val:
            cmd += [flag, str(int(val))]

    def generate():
        global _fetch_running
        _fetch_running = True
        proc = None
        try:
            yield f"data: $ {' '.join(cmd)}\n\n"
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=str(BASE_DIR),
            )
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if line:
                    yield f"data: {line}\n\n"
            proc.wait()
            rc = proc.returncode
            if rc == 0:
                yield "data: ✓ Fetch complete\n\n"
            else:
                yield f"data: ✗ Failed (exit {rc})\n\n"
            yield "event: done\ndata: {}\n\n"
        except GeneratorExit:
            if proc and proc.poll() is None:
                proc.kill()
        except Exception as exc:
            yield f"data: ✗ {exc}\n\n"
            yield "event: done\ndata: {}\n\n"
        finally:
            _fetch_running = False

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _rescore_existing_json():
    """
    Rescore rentals_latest.json with the current scoring formula on startup.
    Also applies OMI polygon fields (omi_loc_mid etc.) to any listing that
    has coordinates but was cached before omi_lookup was introduced.
    """
    rent_path = DASHBOARD_DIR / "rentals_latest.json"
    if not rent_path.exists():
        return
    try:
        data = _json.loads(rent_path.read_text())
        if not data:
            return

        # Apply polygon OMI fields to listings that are missing them
        # (fast, no network — pure in-memory lookup)
        _apply_omi_polygon(data)

        import scoring as _scoring
        scored = _scoring.score_all(data)
        from explain import explain_all
        explain_all(scored)
        clean  = [{k: v for k, v in l.items() if k != 'omi'} for l in scored]
        from dashboard_io import write_snapshot
        write_snapshot(rent_path, clean)
        print(f"  Rescore    → {len(clean)} listings updated")
    except Exception as exc:
        print(f"  Rescore    → skipped ({exc})")


def _rescore_existing_sales_json():
    """Rescore sales_latest.json with the current sale scoring formula on startup."""
    sale_path = DASHBOARD_DIR / "sales_latest.json"
    if not sale_path.exists():
        return
    try:
        data = _json.loads(sale_path.read_text())
        if not data:
            return
        _apply_omi_polygon(data)
        from scoring import score_all_sales as _score_sales
        from explain import explain_all_sales as _explain_sales
        scored = _score_sales(data)
        _explain_sales(scored)
        clean  = [{k: v for k, v in l.items() if k != 'omi'} for l in scored]
        from dashboard_io import write_snapshot
        write_snapshot(sale_path, clean)
        print(f"  Rescore (sales) → {len(clean)} listings updated")
    except Exception as exc:
        print(f"  Rescore (sales) → skipped ({exc})")


@app.route("/data-quality")
def data_quality():
    global _dq_cache, _dq_cache_ts
    if _dq_cache is not None and _time.time() - _dq_cache_ts < _DQ_CACHE_TTL:
        return jsonify(_dq_cache)
    path = DASHBOARD_DIR / "rentals_latest.json"
    if not path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(path, "rental"):
            return jsonify({"summary": {"total_listings": 0}, "listings": []})
    try:
        import data_quality as _dq
        listings = _json.loads(path.read_text())
        result = _dq.audit_all(listings)
        _dq_cache = result
        _dq_cache_ts = _time.time()
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/data-quality/sales")
def data_quality_sales():
    global _DQ_SALE_CACHE, _dq_sale_cache_ts
    if _DQ_SALE_CACHE is not None and _time.time() - _dq_sale_cache_ts < _DQ_CACHE_TTL:
        return jsonify(_DQ_SALE_CACHE)
    path = DASHBOARD_DIR / "sales_latest.json"
    if not path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(path, "sale"):
            return jsonify({"summary": {"total_listings": 0}, "listings": []})
    try:
        import data_quality as _dq
        listings = _json.loads(path.read_text())
        result = _dq.audit_all(listings, mode='sale')
        _DQ_SALE_CACHE = result
        _dq_sale_cache_ts = _time.time()
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/data-quality/listing/<listing_id>")
def data_quality_single(listing_id):
    path = DASHBOARD_DIR / "rentals_latest.json"
    if not path.exists():
        _load_env()
        from supabase_sync import hydrate_local_json
        if not hydrate_local_json(path, "rental"):
            return jsonify({"error": "no data"}), 404
    try:
        import data_quality as _dq
        listings = _json.loads(path.read_text())
        listing = next((l for l in listings if str(l.get("id")) == str(listing_id)), None)
        if listing is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(_dq.audit_single(listing))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/gems")
def gems():
    """Return listings flagged as hidden_gem=True, sorted by score_total descending."""
    path = DASHBOARD_DIR / "rentals_latest.json"
    if not path.exists():
        return jsonify([])
    try:
        listings = _json.loads(path.read_text())
        result = sorted(
            [l for l in listings if l.get("hidden_gem")],
            key=lambda l: l.get("score_total") or 0,
            reverse=True,
        )
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/cache-clear-single", methods=["POST"])
def cache_clear_single():
    body = request.get_json(silent=True) or {}
    listing_id = str(body.get("listing_id", "")).strip()
    if not listing_id:
        return jsonify({"error": "listing_id required"}), 400
    from enrichment_cache import CACHE_PATH as cache_path
    if not cache_path.exists():
        return jsonify({"cleared": False, "reason": "cache not found"}), 404
    try:
        cache = _json.loads(cache_path.read_text())
        # Remove any source-prefixed key matching this listing_id
        removed = []
        for key in list(cache.keys()):
            if key.split(":", 1)[-1] == listing_id:
                del cache[key]
                removed.append(key)
        if removed:
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(_json.dumps(cache, ensure_ascii=False, indent=2))
            tmp.replace(cache_path)
            from datetime import datetime
            print(f"  [cache-clear] {datetime.now():%H:%M:%S} removed {removed}", flush=True)
        global _dq_cache
        _dq_cache = None  # invalidate DQ cache
        return jsonify({"cleared": bool(removed), "listing_id": listing_id, "keys_removed": removed})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── Valuation tab endpoints ──────────────────────────────────────────────────

@app.route("/api/address-autocomplete")
def api_address_autocomplete():
    """
    Address autocomplete for the Valuation tab. Calls Photon (komoot.io,
    free OSM-based geocoder — same provider already used by enrich_geo)
    biased toward Milan, returns up to 5 suggestions with coordinates
    pre-resolved and OMI zone attached. Selecting a suggestion fills the
    form without a second round-trip.
    """
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        return jsonify({"results": []})

    import urllib.parse, urllib.request
    # Bias toward Milan (Duomo coordinates) with a tight location_bias_scale
    params = urllib.parse.urlencode({
        "q":      q + " Milano",
        "lat":    "45.4642",
        "lon":    "9.1900",
        "limit":  "8",
    })
    url = f"https://photon.komoot.io/api/?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "lume/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = _json.loads(resp.read())
    except Exception as exc:
        return jsonify({"results": [], "error": str(exc)}), 200

    try:
        import omi_lookup as _omi
        _has_omi = True
    except Exception:
        _omi = None
        _has_omi = False

    results = []
    for feat in (data.get("features") or [])[:8]:
        if len(results) >= 5: break
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if len(coords) < 2: continue
        lon, lat = float(coords[0]), float(coords[1])
        props = feat.get("properties") or {}
        # Only return results inside the Milan OMI polygon set
        if _has_omi:
            try:
                zone, src = _omi.lookup(lat, lon)
                if src != "polygon" or not zone:
                    continue
            except Exception:
                zone = None
        else:
            zone = None
        # Build a human-readable single-line label
        bits = []
        street = props.get("street") or props.get("name") or ""
        hnum   = props.get("housenumber") or ""
        if street: bits.append(f"{street} {hnum}".strip())
        elif props.get("name"): bits.append(props["name"])
        if props.get("district") or props.get("city"):
            bits.append(props.get("district") or props.get("city"))
        if props.get("postcode"): bits.append(props["postcode"])
        label = ", ".join([b for b in bits if b])
        if not label: continue
        results.append({
            "label":      label,
            "lat":        lat,
            "lng":        lon,
            "omi_zona":   zone.get("zona")   if zone else None,
            "omi_fascia": zone.get("fascia") if zone else None,
            "omi_descr":  zone.get("descr")  if zone else None,
        })
    return jsonify({"results": results})


@app.route("/api/valuation-geocode")
def api_valuation_geocode():
    """
    Geocode a free-form address (Milan-biased) and resolve its OMI zone via
    point-in-polygon. Returns { lat, lng, omi_zona, omi_fascia, omi_descr }
    or { error }. Used by the Valuation tab's address-input live preview.
    """
    address = request.args.get("address", "").strip()
    if not address:
        return jsonify({"error": "no address provided"}), 400

    # Reuse enrich_geo's polygon-validated multi-result geocoder so we
    # automatically reject same-named streets in adjacent municipalities.
    try:
        import enrich_geo as _eg
    except Exception as exc:
        return jsonify({"error": f"geocoder unavailable: {exc}"}), 500

    coords = _eg._geocode(address)
    if not coords:
        # Try once more with explicit "Milano" hint
        coords = _eg._geocode(f"{address}, Milano")
    if not coords:
        return jsonify({"error": "address not found inside Milan"}), 404

    lat, lng = coords
    try:
        import omi_lookup as _omi
        zone, src = _omi.lookup(lat, lng)
    except Exception:
        zone, src = None, "failed"

    if not zone or src != "polygon":
        return jsonify({
            "lat": lat, "lng": lng, "omi_zona": None,
            "error": "coordinates outside Milan OMI zones",
        }), 200

    return jsonify({
        "lat":        lat,
        "lng":        lng,
        "omi_zona":   zone.get("zona"),
        "omi_fascia": zone.get("fascia"),
        "omi_descr":  zone.get("descr"),
        "omi_source": "nominatim+polygon",
    })


@app.route("/api/scrape-listing")
def api_scrape_listing():
    """
    Scrape one listing on demand for the Valuation tab. Reuses the
    Immobiliare __NEXT_DATA__ extraction from fetch_rentals.py — heavy
    (~5 s) because it spins up a real Edge browser, so this is local-only.
    """
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "no url"}), 400
    if "immobiliare.it" not in url and "idealista.it" not in url:
        return jsonify({"error": "unsupported URL — paste an Immobiliare or Idealista listing"}), 400

    try:
        listing = _scrape_listing_sync(url)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    if not listing:
        return jsonify({"error": "could not parse listing — try filling the form manually"}), 422
    return jsonify({"listing": listing})


## ── Listing-availability probe ────────────────────────────────────────────
# Goal: detect when an Immobiliare listing has been delisted (page redirects
# off /annunci/{id}/). Headless Edge fails this — Cloudflare's JS challenge
# blocks every fresh browser session before any URL state can be read. The
# fix is a SINGLE long-lived headed Edge instance that solves Cloudflare's
# challenge once at startup, then keeps the cookies. First probe ~10-20 s
# (cold start + challenge), every subsequent probe ~1-2 s.
#
# Architecture: a dedicated daemon thread owns an asyncio event loop + the
# browser. Flask handlers submit probe jobs via asyncio.run_coroutine_threadsafe
# and block on the result Future. The browser closes only when api.py exits.

import asyncio as _probe_asyncio
import threading as _probe_threading
import time as _probe_time

_probe_loop:   "_probe_asyncio.AbstractEventLoop | None" = None
_probe_thread: "_probe_threading.Thread | None"          = None
_probe_browser_ready = _probe_threading.Event()
_probe_init_lock     = _probe_threading.Lock()
_PROBE_NAVIGATE_TIMEOUT = 12.0


def _ensure_probe_thread():
    """Lazily spin up the probe worker thread + browser. Idempotent;
    safe to call from any Flask handler thread."""
    global _probe_thread, _probe_loop
    with _probe_init_lock:
        if _probe_thread is not None and _probe_thread.is_alive():
            return
        _probe_browser_ready.clear()
        _probe_thread = _probe_threading.Thread(
            target=_probe_thread_main, name="probe-worker", daemon=True)
        _probe_thread.start()
    # Wait up to 30 s for the browser to be ready (first launch is slow
    # because Cloudflare's JS challenge has to resolve). Subsequent
    # _ensure_probe_thread calls return instantly since the event is set.
    _probe_browser_ready.wait(timeout=30.0)


def _probe_thread_main():
    """Owns the asyncio loop + the persistent probe browser."""
    global _probe_loop
    _probe_loop = _probe_asyncio.new_event_loop()
    _probe_asyncio.set_event_loop(_probe_loop)
    try:
        _probe_loop.run_until_complete(_probe_browser_main())
    finally:
        try: _probe_loop.close()
        except Exception: pass
        _probe_loop = None


async def _probe_browser_main():
    """Open the persistent probe browser, prime the anti-bot cookie by
    visiting the Immobiliare homepage, then idle. Probes are scheduled
    on this same loop via asyncio.run_coroutine_threadsafe — they share
    `_probe_browser` via the module-level binding below.

    Same BrowserSession as the scanners (Chrome — the installed Edge 122
    gets Immobiliare's "Access is temporarily restricted" page), own
    profile so it can run while a scan holds the scanner's, minimized so
    a View click doesn't pop a browser window in front of the user."""
    from browser_session import BrowserSession

    global _probe_browser
    print("  [probe] starting persistent probe browser (one-time)…")
    _probe_browser = BrowserSession("immobiliare-probe")
    await _probe_browser.start()
    await _probe_browser.minimize()
    try:
        # Warm-up: hit the homepage so the anti-bot challenge resolves
        # once. Future probes inherit the cookie and skip the challenge.
        await _probe_browser.get("https://www.immobiliare.it/")
        await _probe_asyncio.sleep(4.0)
        print("  [probe] browser ready — anti-bot cookie primed.")
        _probe_browser_ready.set()

        # Idle forever — probes execute on this loop via
        # run_coroutine_threadsafe.
        while True:
            await _probe_asyncio.sleep(3600)
    finally:
        try: _probe_browser.stop()
        except Exception: pass


_probe_browser = None
_probe_inflight_lock = _probe_threading.Lock()   # one probe at a time


async def _probe_one(url: str, listing_id: str) -> dict:
    """Single probe — assumes the browser is already alive and Cloudflare-
    primed.

    Source-agnostic redirect detection: extract the listing's numeric
    id from the URL we sent and check it's still present in the post-
    navigation URL. Works for both Immobiliare (`/annunci/{id}/`) and
    Idealista (`/immobile/{id}/`) without hard-coding either path.

    Per-source not-available text fingerprints:
      • Immobiliare → title "Immobiliare.it" + body "non è più disponibile"
      • Idealista   → 404 / "annuncio non più disponibile" / redirected
                      to /case-affitto-milano/ etc. (no detail-page path)
    """
    if _probe_browser is None:
        return {"available": True, "reason": "unknown",
                "note": "probe browser not initialised"}

    from urllib.parse import urlparse
    import re as _re
    try:
        original = urlparse(url)
        expected_host = original.netloc.lower()
        # Numeric id appearing in the path — both sites use this shape.
        m = _re.search(r"/(\d+)/?(?:$|\?|#)", original.path)
        expected_id = m.group(1) if m else (
            _re.sub(r"\D", "", str(listing_id or "")) or None)
        # The path segment that "we're still on the listing" means.
        # For Immobiliare: /annunci/{id}/   →  /annunci/{id}
        # For Idealista:   /immobile/{id}/  →  /immobile/{id}
        expected_segment = None
        seg = _re.search(r"(/[a-z\-]+/\d+)", original.path)
        if seg:
            expected_segment = seg.group(1)
    except Exception:
        expected_host = ""
        expected_id = None
        expected_segment = None

    try:
        tab = await _probe_browser.get(url)
        await _probe_asyncio.sleep(2.5)
        try:
            current = await tab.evaluate("window.location.href")
        except Exception:
            current = None
        if current:
            cur = urlparse(current)
            same_host = (cur.netloc.lower() == expected_host) if expected_host else True
            on_listing = True
            if expected_segment and expected_segment not in cur.path:
                on_listing = False
            elif expected_id and expected_id not in cur.path:
                on_listing = False
            if not same_host or not on_listing:
                return {"available": False, "reason": "redirected",
                        "current_url": current}

        # Title + body fingerprint — strongest signal for "the page
        # rendered an 'ad gone' placeholder while staying on the URL".
        try:
            title = await tab.evaluate("document.title || ''")
        except Exception:
            title = ""
        try:
            body_snip = await tab.evaluate(
                "(document.body && document.body.innerText || '').slice(0, 1500)"
            )
        except Exception:
            body_snip = ""
        title_str = str(title or "").strip()
        body_lc   = (body_snip or "").lower()

        # Immobiliare placeholder.
        immob_markers = (
            "la pagina che stai cercando non è presente",
            "non è più disponibile",
            "la pagina che stai cercando non e' presente",
        )
        if "immobiliare.it" in expected_host:
            if title_str == "Immobiliare.it" and any(m in body_lc for m in immob_markers):
                return {"available": False, "reason": "not_available_page",
                        "title": title_str}

        # Idealista placeholder — verified empirically 2026-05-25.
        # Delisted/bogus IDs stay on /immobile/{id}/ (no URL redirect)
        # but the page falls back to Idealista's generic homepage:
        #   title:  "Case vendita. Case affitto. Appartamenti. Ville — idealista, N.1 in Italia"
        #   body:   only the cookie banner (consent prompt)
        # Live listings carry a descriptive title that always starts
        # with "Attico/Bilocale/Trilocale/Quadrilocale/.../affitto/vendita".
        # The simplest invariant: a real listing title NEVER starts with
        # "Case vendita. Case affitto" — that's the homepage.
        if "idealista.it" in expected_host:
            tl = title_str.lower()
            if (tl.startswith("case vendita")
                    or tl.startswith("case affitto")
                    or "case vendita. case affitto" in tl):
                return {"available": False, "reason": "not_available_page",
                        "title": title_str}

        # Positive signal: id is in the page title → almost certainly live.
        if expected_id and expected_id in title_str:
            return {"available": True, "reason": "ok"}
        try:
            raw = await tab.evaluate("JSON.stringify(window.__NEXT_DATA__)")
        except Exception:
            raw = None
        if raw:
            return {"available": True, "reason": "ok"}
        # No fingerprint matched — default to available so we never show
        # a false-positive archive prompt.
        return {"available": True, "reason": "unknown",
                "note": "no fingerprint matched — defaulting to available"}
    except Exception as exc:
        return {"available": True, "reason": "unknown",
                "note": f"probe error: {exc}"}


@app.route("/api/check-listing-availability", methods=["POST"])
def api_check_listing_availability():
    """Probe a listing's detail page and report availability.

    Body: {listing_id, url, listing_type?}
    Returns {available: bool, reason: 'ok'|'redirected'|'unknown', ...}

    First call after server start blocks 10-20 s while the persistent
    Edge instance starts + clears Cloudflare. Subsequent calls take
    ~2-3 s each. Probes are serialised by _probe_inflight_lock to keep
    the single browser tab consistent.
    """
    body = request.get_json(force=True, silent=True) or {}
    lid  = str(body.get("listing_id") or "").strip()
    url  = (body.get("url") or "").strip()
    if not lid:
        return jsonify({"error": "listing_id required"}), 400
    if not url:
        url = f"https://www.immobiliare.it/annunci/{lid}/"

    _ensure_probe_thread()
    if _probe_loop is None or not _probe_browser_ready.is_set():
        return jsonify({"available": True, "reason": "unknown",
                        "note": "probe browser not yet ready"}), 200

    with _probe_inflight_lock:
        try:
            fut = _probe_asyncio.run_coroutine_threadsafe(
                _probe_one(url, lid), _probe_loop)
            result = fut.result(timeout=_PROBE_NAVIGATE_TIMEOUT)
        except Exception as exc:
            return jsonify({"available": True, "reason": "unknown",
                            "note": f"probe crashed: {exc}"}), 200
    return jsonify(result)


def _scrape_listing_sync(url: str) -> dict | None:
    """Run a single-listing scrape via nodriver. Blocks ~5s."""
    import asyncio
    try:
        return asyncio.run(_scrape_listing_async(url))
    except RuntimeError:
        # Already inside an event loop (rare in Flask threaded mode) — use a
        # nested loop. asyncio.new_event_loop is the conservative path.
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_scrape_listing_async(url))
        finally:
            loop.close()


async def _scrape_listing_async(url: str) -> dict | None:
    """
    Scrape one listing. Opens a browser VISIBLY so the user can solve the
    Immobiliare/Idealista bot-check captcha if it appears. Polls the page
    for up to SCRAPE_TIMEOUT seconds waiting for the real listing data to
    appear. This mirrors the manual-captcha pattern the daemon scanner
    uses in fetch_rentals.py.
    """
    import asyncio as _asyncio
    from browser_session import BrowserSession

    is_immobiliare = "immobiliare.it" in url
    is_idealista   = "idealista.it" in url

    SCRAPE_TIMEOUT = 30.0   # gives the user time to solve a manual captcha
    POLL_INTERVAL  = 1.0

    def _find_real_estate(nd):
        """Walk parsed __NEXT_DATA__ looking for a realEstate dict. Some
        Immobiliare layouts ship realEstate as a JSON-encoded *string* or
        wrap queries in malformed entries — we tolerate both and only
        return a dict that has `properties` (the actual listing payload).
        """
        if not isinstance(nd, dict):
            return None

        def _coerce(v):
            """Accept a dict, or a JSON-string that decodes to a dict.
            Returns None for anything else."""
            if isinstance(v, dict):
                return v
            if isinstance(v, str):
                try:
                    parsed = _json.loads(v)
                    return parsed if isinstance(parsed, dict) else None
                except Exception:
                    return None
            return None

        def _is_real_estate(v):
            d = _coerce(v)
            return d if (d is not None and d.get("properties")) else None

        # Fast path: dehydratedState queries
        props_root = nd.get("props") if isinstance(nd.get("props"), dict) else {}
        page_props = props_root.get("pageProps") if isinstance(props_root.get("pageProps"), dict) else {}
        queries = (page_props.get("dehydratedState") or {}).get("queries") or []
        if isinstance(queries, list):
            for q in queries:
                if not isinstance(q, dict): continue
                state = q.get("state") if isinstance(q.get("state"), dict) else {}
                data  = state.get("data")
                data  = _coerce(data) or {}
                re_v  = _is_real_estate(data.get("realEstate"))
                if re_v: return re_v

        # Second path: realEstate placed directly on pageProps
        re_v = _is_real_estate(page_props.get("realEstate"))
        if re_v: return re_v

        # DFS fallback — find any dict with 'realEstate' whose decoded value
        # is itself a dict carrying 'properties'.
        stack, seen = [nd], 0
        while stack and seen < 5000:
            seen += 1
            v = stack.pop()
            if isinstance(v, dict):
                cand = _is_real_estate(v.get("realEstate"))
                if cand: return cand
                stack.extend(v.values())
            elif isinstance(v, list):
                stack.extend(v)
        return None

    # Chrome via the shared session (Edge 122 is blocked by Immobiliare).
    browser = BrowserSession("immobiliare-tools")
    await browser.start()
    try:
        tab = await browser.get(url)
        # Bring the window forward so the user notices the captcha
        try: await tab.activate()
        except Exception: pass

        deadline = _asyncio.get_event_loop().time() + SCRAPE_TIMEOUT

        if is_immobiliare:
            re_data = None
            while _asyncio.get_event_loop().time() < deadline:
                text = await tab.evaluate(
                    "(()=>{const el=document.getElementById('__NEXT_DATA__');return el?el.textContent:null;})()"
                )
                if text:
                    try:
                        nd = _json.loads(text)
                    except Exception:
                        nd = None
                    re_data = _find_real_estate(nd) if nd else None
                    if re_data:
                        break
                await _asyncio.sleep(POLL_INTERVAL)
            if not re_data:
                return None
            return _parse_immobiliare_detail(re_data)

        if is_idealista:
            dom = None
            while _asyncio.get_event_loop().time() < deadline:
                dom = await tab.evaluate("""
                  (() => {
                    const t = sel => { const el=document.querySelector(sel); return el?(el.innerText||el.textContent||'').trim():''; };
                    return {
                      price_text:     t('.info-data-price') || t('[class*="price"]'),
                      size_text:      t('[class*="size-feature"]') || t('[class*="superficie"]'),
                      rooms_text:     t('[class*="rooms"]') || t('[class*="locali"]'),
                      floor_text:     t('[class*="floor"]') || t('[class*="piano"]'),
                      address_text:   t('.main-info__title-minor') || t('h1.jumbotron-title') || t('.txt-title'),
                      condition_text: t('[class*="condition"]') || t('[class*="stato"]'),
                    };
                  })()
                """)
                # Real listing has at least price + size populated
                if dom and dom.get("price_text") and dom.get("size_text"):
                    return _parse_idealista_detail(dom)
                await _asyncio.sleep(POLL_INTERVAL)
            return None
    finally:
        # Was `await browser.close()` — no such method; the swallowed error
        # left every scrape's browser running.
        browser.stop()
    return None


def _parse_immobiliare_detail(re_data) -> dict:
    """Pull a Valuation-tab-shaped dict from Immobiliare's realEstate object.
    Uses the same field-alias logic as fetch_rentals.parse_rental — the
    Immobiliare API uses inconsistent key names across pages so each field
    needs multiple fallbacks. Defensive against unexpected shapes too."""
    re_data = re_data if isinstance(re_data, dict) else {}

    def _d(v): return v if isinstance(v, dict) else {}
    def _int(v):
        try: return int(float(str(v).split(" ")[0]))
        except Exception: return None

    def _bool(*vals):
        """Coerce the first truthy/known-falsy candidate into bool. Returns
        None if every candidate is None (= "unknown")."""
        for v in vals:
            if v is None: continue
            if isinstance(v, bool): return v
            if isinstance(v, (int, float)): return bool(v)
            if isinstance(v, str):
                s = v.strip().lower()
                if s in ("", "null"): continue
                return s not in ("false", "no", "0")
        return None

    props_list = re_data.get("properties") if isinstance(re_data.get("properties"), list) else []
    prop       = _d(props_list[0]) if props_list else {}
    price_data = _d(re_data.get("price"))
    location   = _d(prop.get("location"))
    floor_raw  = _d(prop.get("floor"))

    # Build a feature-type set (Immobiliare ships some signals only here)
    feats_list = prop.get("features") if isinstance(prop.get("features"), list) else (
                 re_data.get("features") if isinstance(re_data.get("features"), list) else [])
    feat_types: set = set()
    feat_labels: str = ""
    for f in feats_list:
        if isinstance(f, dict):
            ft = (f.get("type") or f.get("name") or "")
            feat_types.add(str(ft).lower())
            feat_labels += " " + str(f.get("label") or "").lower()

    def _feat_has(*keywords):
        for k in keywords:
            kl = k.lower()
            if kl in feat_types: return True
            if kl in feat_labels: return True
        return False

    # Condition — try the same priority chain as parse_rental
    typology = _d(re_data.get("typology"))
    condition = (prop.get("ga4Condition")
                 or prop.get("condition")
                 or typology.get("name")
                 or "")
    if isinstance(condition, dict):
        condition = condition.get("value") or ""
    condition = str(condition or "").strip().lower()

    # Elevator
    elevator = _bool(prop.get("elevator"), prop.get("hasElevator"))

    # Balcony / terrace / garden
    has_balcony = _bool(prop.get("hasBalcony"), prop.get("balcony"),
                        prop.get("hasTerrace"), prop.get("terrace"),
                        prop.get("hasGarden"), prop.get("garden"))
    if has_balcony is None and _feat_has("balcony","terrace","garden","balcon","terrazza","giardino"):
        has_balcony = True

    # Parking / box / garage
    has_parking = _bool(prop.get("hasParking"), prop.get("parking"),
                        prop.get("hasGarage"), prop.get("garage"),
                        prop.get("hasBox"), prop.get("box"))
    if has_parking is None and _feat_has("parking","garage","box","parcheggio","posto auto"):
        has_parking = True

    # Furnished
    furnished = _bool(prop.get("furnished"), prop.get("isFurnished"),
                      prop.get("arredato"), re_data.get("furnished"))
    if furnished is None and _feat_has("arredato","furnished"):
        furnished = True

    return {
        "source":      "immobiliare",
        "address":     location.get("address") or "",
        "latitude":    location.get("latitude"),
        "longitude":   location.get("longitude"),
        "sqm":         _int(prop.get("surface") or prop.get("surfaceValue")),
        "price":       _int(price_data.get("value")),
        "rooms":       _int(prop.get("rooms")),
        "floor_n":     _int(floor_raw.get("value") or floor_raw.get("abbreviation")),
        "floor_label": str(floor_raw.get("abbreviation") or ""),
        "condition":   condition,
        "elevator":    elevator,
        "has_balcony": has_balcony,
        "has_parking": has_parking,
        "furnished":   furnished,
    }


def _parse_idealista_detail(dom: dict) -> dict:
    """Pull a Valuation-tab-shaped dict from an Idealista detail page DOM."""
    import re as _re
    def _int(txt):
        s = str(txt or "").replace(".", "").replace(",", "")
        m = _re.search(r"\d+", s)
        return int(m.group(0)) if m else None
    return {
        "source":      "idealista",
        "address":     dom.get("address_text") or "",
        "latitude":    None,
        "longitude":   None,
        "sqm":         _int(dom.get("size_text")),
        "price":       _int(dom.get("price_text")),
        "rooms":       _int(dom.get("rooms_text")),
        "floor_n":     _int(dom.get("floor_text")),
        "floor_label": str(dom.get("floor_text") or ""),
        "condition":   str(dom.get("condition_text") or "").lower(),
        "elevator":    None,
        "has_balcony": None,
        "has_parking": None,
        "furnished":   None,
    }


def _supabase_autosync_watcher() -> None:
    """
    Background loop: when data.noindex/milano_{rentals,sales}_latest.json is rewritten
    (a scanner cycle finished, or rescore/enrich mutated it), push the new
    rows to Supabase so the deployed dashboard sees them on next reload.

    Without this, locally-triggered scans only update the JSON on disk —
    Supabase stays stale until the daily GitHub Actions sync runs.

    Quietly no-ops when SUPABASE_URL / SUPABASE_SERVICE_KEY aren't set.
    """
    import os as _os
    import time as _t
    _load_env()
    if not (_os.environ.get("SUPABASE_URL") and _os.environ.get("SUPABASE_SERVICE_KEY")):
        print("  Autosync  → disabled (Supabase env not set)", flush=True)
        return

    # The active city's file (scope: Milan rentals). Was the legacy
    # rentals_latest.json / sales_latest.json, which nothing current writes
    # except a start-up rescore — so restarts pushed May data online, and
    # the nightly scans never reached Supabase on their own.
    paths = [
        (data_dir.listings_path("milano", "rental"), "rental"),
        (data_dir.listings_path("milano", "sale"), "sale"),     # sales_scan.py
        (data_dir.listings_path("la_maddalena", "sale"), "sale"),     # sea_sales.py
    ]
    # Prime baselines from current mtime so we don't re-push on startup.
    last_mtime: dict[str, float] = {
        str(p): (p.stat().st_mtime if p.exists() else 0.0) for p, _ in paths
    }
    print("  Autosync  → watching data.noindex/milano_*_latest.json for scanner cycles", flush=True)

    POLL_SEC    = 30
    QUIET_SEC   = 10  # require file unchanged for this long before syncing
                      # (avoids pushing mid-write while scoring is still flushing)
    while True:
        _t.sleep(POLL_SEC)
        try:
            from supabase_sync import push_local_json
        except Exception as exc:
            print(f"  [autosync] import failed, stopping: {exc}")
            return

        for path, kind in paths:
            if not path.exists():
                continue
            mtime = path.stat().st_mtime
            prev  = last_mtime.get(str(path), 0.0)
            if mtime <= prev:
                continue
            # Already pushed by whoever wrote it (rescore, enrichment).
            from supabase_sync import PUSHED_MTIME
            if PUSHED_MTIME.get(str(path)) == mtime:
                last_mtime[str(path)] = mtime
                continue
            # Wait until the file has been quiet for QUIET_SEC — avoids
            # racing the scanner's atomic .tmp → final replace.
            if _t.time() - mtime < QUIET_SEC:
                continue
            try:
                ok = push_local_json(path, kind)
                last_mtime[str(path)] = mtime
                if ok:
                    print(f"  [autosync] pushed {path.name} → Supabase", flush=True)
            except Exception as exc:
                print(f"  [autosync] push {path.name} failed: {exc}", flush=True)


if __name__ == "__main__":
    # Load saved scan prefs (written by the dashboard whenever filters change)
    _prefs = {}
    if SCAN_PREFS_PATH.exists():
        try:
            _prefs = _json.loads(SCAN_PREFS_PATH.read_text())
        except Exception:
            pass

    # (The start-up rescore of the legacy rentals_latest.json /
    # sales_latest.json is gone: the autosync watcher then pushed that May
    # data over the live Milan rows — 2026-10-14. Milan is rescored by the
    # scanners, the enrichment worker and /api/rescore.)

    # Sweep for orphan scanner daemons from previous api.py sessions —
    # without this, restarting api.py leaves any --daemon subprocess
    # alive and it keeps cron-firing scans every 60 min as a ghost
    # (we have no Popen handle to terminate it later, so /stop-scanner
    # can't reach it from the UI either).
    _ghosts = _sweep_orphan_scanner_pids()
    if _ghosts:
        print(f"  Orphan sweep → reaped {len(_ghosts)} ghost daemons: {_ghosts}",
              flush=True)

    # Auto-push to Supabase whenever a scan cycle rewrites the local JSON.
    # Background daemon — dies with the parent process on Ctrl+C.
    threading.Thread(target=_supabase_autosync_watcher, daemon=True).start()
    threading.Thread(target=_daemon_watchdog, daemon=True).start()

    print(f"\n  Immobiliare Scorer")
    print(f"  Dashboard  → http://localhost:8000/")
    print(f"  Scanner    → stopped (start from dashboard when needed)")
    print(f"  Ctrl+C to stop\n")
    app.run(host="0.0.0.0", port=8000, debug=False, threaded=True)
