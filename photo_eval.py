"""Read a listing's photos with Claude and record what they show.

Only the best listings are read (score ≥ 90; --gems adds every Hidden
Gem): the point is to check whether a top listing holds up once you look
at the flat — dated kitchen,
renders instead of photos, a basement — not to describe all 12k listings.

Runs on the Claude subscription, not API tokens: either `claude -p` (the
Claude Code CLI, logged in once with `claude` → /login) or a Claude Code
session that reads the sheets itself. Efficiency comes from:
  - up to 9 photos per listing, small (≤ 512 px), on ONE numbered 3×3 sheet
    (~2.4k image tokens per listing instead of ~1.5k per full-size photo);
  - several listings per call, plain JSON out, no tools;
  - a cache keyed by the photo URLs: a listing is read again only when its
    photos change.

    python3 photo_eval.py select --pilot 50     # queue (a seeded sample)
    python3 photo_eval.py select                # all top listings not read yet
    python3 photo_eval.py sheets                # download + build the sheets
    python3 photo_eval.py run                   # claude -p (Sonnet, low effort), batches of 8
    python3 photo_eval.py ingest results.json   # store answers from a session
    python3 photo_eval.py report                # agreement with stated condition

Files: photo_eval_cache/ (queue, sheets, batches) and data.noindex/photo_eval_milano.json
(the answers) — both local, not in git.
"""
from __future__ import annotations

import data_dir
import argparse
import base64
import hashlib
import io
import json
import random
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = data_dir.listings_path("milano", "rental")   # data.noindex/: no Spotlight
CACHE = BASE / "photo_eval_cache"
SHEETS = CACHE / "sheets"
QUEUE = CACHE / "queue.json"
RESULTS = data_dir.path("photo_eval_milano.json")   # data.noindex/: no Spotlight
PROMPT = BASE / "photo_eval_prompt.md"
# The user's own verdicts on photos Sonnet read (Details → "Tu cosa ne
# pensi?", api.py /api/photo-feedback). They override Sonnet's for that
# listing (scoring.load_photo_evals) and teach the next readings
# (calibration_text, appended to the rubric). Tracked in git: it's the
# user's labelled data, not a cache.
FEEDBACK = BASE / "photo_feedback_milano.json"
CALIBRATION_MAX = 15

TILE_W, TILE_H = 512, 384
# Every photo the listing has (9 until 2026-10-25 — the user: "look at all
# of them"; 3,169 read listings had more, and a "bilocale" with no bed in
# any photo passed as having a bedroom), 9 to a sheet, numbered across.
MAX_PHOTOS = 45
PER_SHEET = 9
MIN_PHOTOS = 4      # fewer can't show the flat — Idealista cards carry one
                    # photo until its listing page is read (listing_details.py)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0 Safari/537.36")

CONDITION_FROM_LISTING = {   # stated condition → the 1–5 scale of the prompt
    "da ristrutturare": 1, "buono": 3, "abitabile": 3, "ottimo": 4,
    "ristrutturato": 4, "nuovo": 5, "in costruzione": 5,
}


# ── Data ─────────────────────────────────────────────────────────────────────
SALES = data_dir.listings_path("milano", "sale")     # sales_scan.py
SEA_CITY = "la_maddalena"
SEA_SALES = data_dir.listings_path(SEA_CITY, "sale")     # sea_sales.py
# Told with each of its flats rather than in the rubric, so Milan's readings
# don't move.
SEA_NOTE = ("La Maddalena, an island in Sardinia, not Milan: a holiday home. Sea, beaches and rocks in the photos are "
            "expected — never \"not_in_city\". Say in the notes which outdoor space (terrace, garden, veranda), sea "
            "view and air conditioning the photos show.")


def load_listings() -> list[dict]:
    """Rentals and, since 2026-10-18, the sales of the chosen sale areas;
    La Maddalena's since 2026-12-24."""
    for _ in range(5):          # the scanners may be rewriting the file
        try:
            rows = json.loads(DATA.read_text())
            break
        except json.JSONDecodeError:
            time.sleep(2)
    else:
        raise SystemExit("could not read " + str(DATA))
    for path in (SALES, SEA_SALES):
        try:
            rows += json.loads(path.read_text())
        except (OSError, ValueError):
            pass
    return rows


def load_results() -> dict:
    try:
        return json.loads(RESULTS.read_text())
    except (OSError, ValueError):
        return {}


def save_results(res: dict) -> None:
    tmp = RESULTS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(res, ensure_ascii=False, indent=1))
    tmp.replace(RESULTS)


# ── The user's verdicts ──────────────────────────────────────────────────────
DEALS = ("confirms", "doubt", "contradicts")


def load_feedback() -> dict:
    try:
        return json.loads(FEEDBACK.read_text())
    except (OSError, ValueError):
        return {}


CASA_VERA = ("yes", "almost", "no")


def save_feedback(listing: dict, deal: str | None, note: str = "", grade=None,
                  casa_vera: str | None = None) -> dict | None:
    """Store (or, with no deal, no casa vera verdict and no note, remove) the
    user's verdict on a listing's photos, next to what Sonnet said about the
    same photos."""
    lid = str(listing["id"])
    fb = load_feedback()
    note = (note or "").strip()[:500]
    casa_vera = casa_vera if casa_vera in CASA_VERA else None
    if deal not in DEALS and not note and not casa_vera:
        fb.pop(lid, None)
        entry = None
    else:
        r = load_results().get(lid) or {}
        try:
            grade = min(10.0, max(1.0, round(float(grade) * 2) / 2)) if grade not in (None, "") else None
        except (TypeError, ValueError):
            grade = None
        entry = {"at": datetime.now().isoformat(timespec="seconds"),
                 "deal": deal if deal in DEALS else None, "note": note, "grade": grade,
                 "casa_vera": casa_vera,
                 "fingerprint": fingerprint(photo_urls(listing)),
                 "sonnet": {k: r.get(k) for k in ("deal_check", "confidence", "grade", "note_it", "red_flags",
                                                  "living", "entrance", "wardrobes", "bathroom_window", "tags")},
                 "context": context(listing)}
        fb[lid] = entry
    tmp = FEEDBACK.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(fb, ensure_ascii=False, indent=1))
    tmp.replace(FEEDBACK)
    return entry


def calibration_text(limit: int = CALIBRATION_MAX) -> str:
    """The user's corrections, for the rubric: disagreements first, then
    agreements that say why, newest first."""
    fb = [e for e in load_feedback().values() if (e.get("sonnet") or {}).get("deal_check")]
    if not fb:
        return ""
    fb.sort(key=lambda e: e.get("at") or "", reverse=True)
    fb.sort(key=lambda e: e.get("deal") == e["sonnet"].get("deal_check"))   # stable: newest first within
    lines = []
    for e in fb[:limit]:
        c, s = e.get("context") or {}, e["sonnet"]
        what = ", ".join(f"{k} {v}" for k, v in c.items() if k in ("rent_eur_month", "for_sale_price_eur", "sqm", "rooms", "area") and v)
        said = (f'you said "{s.get("deal_check")}" ({s.get("confidence")})'
                + (f', grade {s["grade"]}' if s.get("grade") is not None else "") + f': {s.get("note_it") or ""}').strip()
        theirs = (f'they said "{e.get("deal") or s.get("deal_check")}"'
                  + (f', grade {e["grade"]}' if e.get("grade") is not None else "")
                  + (f': {e["note"]}' if e.get("note") else ""))
        lines.append(f"- {what} — {said} → {theirs}")
    return ("\n\nCalibration — verdicts of the person these readings are for, who looked at the same "
            "photos (newest first, disagreements first). Judge the way they do:\n" + "\n".join(lines))


def calibration_living(limit: int = CALIBRATION_MAX) -> str:
    """The user's "casa vera" verdicts next to the living-room checklist
    Sonnet gave the same flat — how they judge a living room."""
    fb = [e for e in load_feedback().values() if e.get("casa_vera") and (e.get("sonnet") or {}).get("living")]
    if not fb:
        return ""
    fb.sort(key=lambda e: e.get("at") or "", reverse=True)
    lines = []
    for e in fb[:limit]:
        c, s = e.get("context") or {}, e["sonnet"]
        what = ", ".join(f"{k} {v}" for k, v in c.items() if k in ("rent_eur_month", "sqm", "rooms", "area") and v)
        lines.append(f"- {what} — you said living {s.get('living')}, entrance {s.get('entrance')}, "
                     f"wardrobes {s.get('wardrobes')} → their verdict: casa vera {e['casa_vera']}"
                     + (f": {e['note']}" if e.get("note") else ""))
    return ("\n\nCalibration — is it a real home (casa vera)? The person's own verdicts on flats you read "
            "(newest first). Read the living room the way they see it:\n" + "\n".join(lines))


def photo_urls(l: dict) -> list[str]:
    """Unique interior-ish photos, small size: Immobiliare's 640 px variant,
    Idealista's 480 px; agency logos and duplicate formats dropped."""
    out, seen = [], set()
    for u in l.get("photos") or ([l["thumbnail"]] if l.get("thumbnail") else []):
        if not isinstance(u, str) or u.endswith(".gif"):
            continue
        if "im-cdn.it/image/" in u:
            u = re.sub(r"/[a-z]+(?:-c)?\.jpg$", "/xs-c.jpg", u)
            key = u
        elif "idealista" in u:
            if "image.master" not in u:
                continue
            u = re.sub(r"/blur/[^/]+/", "/blur/480_360_mq/", re.sub(r"\.webp$", ".jpg", u))
            key = u.rsplit("/", 1)[-1].split(".")[0]
        else:
            key = u
        if key in seen:
            continue
        seen.add(key)
        out.append(u)
    return out[:MAX_PHOTOS]


def fingerprint(urls: list[str]) -> str:
    return hashlib.sha1("\n".join(urls).encode()).hexdigest()[:12]


MIN_SCORE = 70      # photos are read for the best listings only (90, 80, 75 until 2026-10-19; the user: read more)


def is_top(l: dict, min_score: int = MIN_SCORE, gems: bool = False) -> bool:
    """Live, scored ≥ min_score (or a Hidden Gem when gems=True). Idealista
    rows never seen since its scans started stamping dates are left out —
    they are almost always gone."""
    if l.get("is_stale") or l.get("excluded") or l.get("_excluded"):
        return False
    if l.get("source") == "idealista" and not l.get("last_seen_date"):
        return False
    if l.get("city") == SEA_CITY:
        return True              # ~100 flats, all within the user's price: every one
    return (l.get("score_total") or 0) >= min_score or (gems and bool(l.get("hidden_gem")))


def fair_candidate(l: dict) -> bool:
    """A flat priced like its neighbours in a good location, photos never
    read: the "Fair pick" label needs a photo grade, and the reading only
    took listings scored 70+, which a fair price rarely reaches (2026-10-25:
    1,664 such rentals unread, 629 under €1,300)."""
    d = l.get("comps_delta_pct")
    return (d is not None and -5 <= d <= 5 and (l.get("score_location") or 0) >= 70
            and not l.get("is_stale") and not l.get("excluded") and not l.get("_excluded")
            and not l.get("price_suspect") and not l.get("is_room_let") and bool(l.get("rent_mo"))
            and len(photo_urls(l)) >= MIN_PHOTOS)


def context(l: dict) -> dict:
    """What the reader is told about the listing — not its stated condition,
    so the photo judgement stays blind and can be checked against it."""
    floor = l.get("floor_n")
    return {
        "id": str(l["id"]),
        "label": ("Hidden Gem" if l.get("hidden_gem") else
                  "Great Value" if l.get("good_value") else "High score"),
        "area": SEA_NOTE if l.get("city") == SEA_CITY else l.get("neighbourhood"),
        **({"for_sale_price_eur": l.get("price")} if _is_sale(l)
           else {"rent_eur_month": l.get("rent_mo") or l.get("price")}),
        "sqm": l.get("sqm"),
        "rooms": l.get("rooms"),
        "bedrooms": l.get("bedrooms"),
        "floor": floor,
        "lift": l.get("elevator"),
        "discount_vs_nearby_pct": l.get("comps_sale_delta_pct") if _is_sale(l) else l.get("comps_delta_pct"),
        "photos_on_site": l.get("photo_count"),
        # The listing's own words, when a page or Subito gave them: they say
        # what photos don't ("divano letto", "soppalco", "monolocale").
        **({"description": l["description"][:1500]} if l.get("description") else {}),
    }


def _is_sale(l: dict) -> bool:
    return l.get("source") in ("sale", "idealista_sale")


# ── select ───────────────────────────────────────────────────────────────────
def cmd_select(args) -> None:
    rows = load_listings()
    done = load_results()
    tops = [l for l in rows if is_top(l, args.min_score, args.gems)]
    top = [l for l in tops if len(photo_urls(l)) >= MIN_PHOTOS]
    few = [l for l in tops if len(photo_urls(l)) < MIN_PHOTOS]
    print(f"top listings: {len(tops)} · too few photos (< {MIN_PHOTOS}) for now: {len(few)} "
          f"({sum(1 for l in few if l.get('source') == 'idealista')} Idealista)")
    todo = [l for l in top
            if done.get(str(l["id"]), {}).get("fingerprint") != fingerprint(photo_urls(l))]
    if args.pilot:
        rnd = random.Random(args.seed)
        todo = rnd.sample(todo, min(args.pilot, len(todo)))
    try:
        from focus_areas import tier_rank    # where the user is searching: zone A, then B
    except Exception:
        tier_rank = lambda l: 2
    # La Maddalena after the flats in the user's zones, before the rest of Milan.
    todo.sort(key=lambda l: (1.5 if l.get("city") == SEA_CITY else tier_rank(l), -(l.get("score_total") or 0)))
    # Then fair-price candidates never read: the user's zones first, cheapest first.
    have = {str(l["id"]) for l in todo}
    fair = [l for l in rows if fair_candidate(l) and str(l["id"]) not in have
            and str(l["id"]) not in done and not is_top(l, args.min_score, args.gems)]
    fair.sort(key=lambda l: (tier_rank(l), l.get("rent_mo") or 0))
    todo += fair
    # Then readings of an older rubric: every one since 2026-10-19 (the user
    # wants the grade everywhere; ~776 then, ~1.5M tokens) — where the user
    # searches and the labelled deals first.
    seen_ids = {str(l["id"]) for l in todo}
    again = [l for l in top if str(l["id"]) not in seen_ids
             and (outdated(done.get(str(l["id"])), l) or missed_words(done.get(str(l["id"])), l)
                  or needs_bedrooms(done.get(str(l["id"])), l))]
    # Where the user searches, then labelled deals and the ones a photo
    # verdict capped (they may get their label back), then the rest.
    again.sort(key=lambda l: (tier_rank(l),
                              not (l.get("good_value") or l.get("hidden_gem") or l.get("photo_deal") == "contradicts"),
                              -(l.get("score_total") or 0)))
    todo += again
    # Before all of it: the flats the user would live in (focus_areas.json
    # "criteria") whose reading doesn't say the floors or the living room —
    # the Parquet and Liveable living room filters read those (2026-10-31:
    # known for 39 % / 32 % of such rentals, 19 % / 15 % of sales). One copy
    # per flat: its twins share the reading (scoring.twin_photo_evals).
    crit = criteria_queue(rows, done)
    crit_ids = {str(l["id"]) for l in crit}
    todo = crit + [l for l in todo if str(l["id"]) not in crit_ids]
    CACHE.mkdir(exist_ok=True)
    QUEUE.write_text(json.dumps([{**context(l), "photos": photo_urls(l),
                                  "floorplans": (l.get("floorplans") or [])[:4],
                                  **({"_criteria": True} if str(l["id"]) in crit_ids else {})}
                                 for l in todo],
                                ensure_ascii=False, indent=1))
    print(f"readable: {len(top)} · to read: {len(todo)} ({len(crit)} for your criteria first, "
          f"{len(again)} again, older rubric) → {QUEUE}")


def lacks_layout(r: dict | None) -> bool:
    """The reading doesn't say the floors, whether there's a living room, or
    (rubric 7) the living-room checklist the casa vera verdict needs."""
    f = (r or {}).get("features") or {}
    return not f.get("floors") or f.get("separate_living") is None or not (r or {}).get("living")


def criteria_queue(rows: list, done: dict) -> list:
    """Flats fitting the user's criteria whose photos would tell the floors
    or the living room: never read, photos changed, or an older reading the
    run step reads again — one per flat, zone A first, then best score."""
    try:
        from focus_areas import fits_criteria, tier_rank
    except Exception:
        return []
    out, groups = [], set()
    for l in sorted(rows, key=lambda x: (-len(photo_urls(x)), -(x.get("score_total") or 0))):
        if not fits_criteria(l) or len(photo_urls(l)) < MIN_PHOTOS:
            continue
        r = done.get(str(l["id"]))
        g = l.get("dup_group") or l["id"]
        if g in groups or not (lacks_layout(r) or second_look(r, l)):
            continue
        if r and r.get("fingerprint") == fingerprint(photo_urls(l)) and not (
                outdated(r, l) or missed_words(r, l) or needs_bedrooms(r, l)):
            continue                     # read as it is now: reading again says the same
        groups.add(g)
        out.append(l)
    out.sort(key=lambda l: (tier_rank(l), -(l.get("score_total") or 0)))   # zone A first
    return out


# ── sheets ───────────────────────────────────────────────────────────────────
def _fetch(url: str) -> bytes | None:
    # Some Immobiliare photos lack the 640 px variant: fall back to larger ones.
    tries = [url] + ([url.replace("/xs-c.jpg", v) for v in ("/s-c.jpg", "/m-c.jpg")]
                     if url.endswith("/xs-c.jpg") else [])
    referer = ("https://www.idealista.it/" if "idealista" in url else
               "https://www.subito.it/" if "sbito.it" in url else
               "https://www.casa.it/" if "casa.it" in url else "https://www.immobiliare.it/")
    for u in tries:
        req = urllib.request.Request(u, headers={"User-Agent": UA, "Referer": referer})
        try:
            # 8 s, not 20: on 2026-12-13 slow Idealista photos made one
            # reading take 64 min and the Idealista slot wait 41 min.
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.read()
        except Exception:
            time.sleep(0.5)
    return None


def sheet_paths(item: dict) -> list[Path]:
    """The listing's sheets, 9 photos each — named after the photos they
    show, so a changed gallery gets new ones."""
    fp, n = fingerprint(item["photos"]), -(-len(item["photos"]) // PER_SHEET)
    return [SHEETS / f"{item['id']}-{fp}-{k + 1}.jpg" for k in range(n)]


def plan_path(item: dict) -> Path | None:
    """The floor plan sheet, when the listing page gave plans."""
    plans = item.get("floorplans") or []
    return SHEETS / f"{item['id']}-{fingerprint(plans)}-plan.jpg" if plans else None


def _sheets_ready(item: dict) -> bool:
    paths = sheet_paths(item)
    return bool(paths) and all(p.exists() for p in paths)


# Every photo downloaded is kept at tile size (~30 KB), so a re-read — a new
# rubric, a floor plan arriving later — builds its sheets without fetching
# again (2026-10-25, the user: "once we've looked at them, why download them
# every time?"). prune_photo_cache drops the ones no listing shows any more.
PHOTO_CACHE = CACHE / "photos"
PROGRESS = CACHE / "progress.json"        # the reading in progress: {total, done, started, at}


def _photo_path(url: str) -> Path:
    return PHOTO_CACHE / (hashlib.sha1(url.encode()).hexdigest()[:20] + ".jpg")


def _tile(url: str):
    from PIL import Image
    p = _photo_path(url)
    if p.exists():
        try:
            return Image.open(p).convert("RGB")
        except Exception:
            p.unlink(missing_ok=True)
    raw = _fetch(url)
    time.sleep(0.3)                     # gentle on the portals' CDNs — only for real downloads
    if not raw:
        return None
    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        return None
    im.thumbnail((TILE_W, TILE_H))
    PHOTO_CACHE.mkdir(parents=True, exist_ok=True)
    im.save(p, "JPEG", quality=82)
    return im


def prune_photo_cache(rows: list | None = None) -> int:
    """Delete cached photos no live listing shows any more, and the sheets of
    the old naming ({id}.jpg, before 2026-10-25). Returns files removed."""
    rows = load_listings() if rows is None else rows
    keep = {_photo_path(u).name for l in rows if not l.get("is_stale")
            for u in photo_urls(l) + list(l.get("floorplans") or [])}
    n = 0
    if PHOTO_CACHE.exists():
        for p in PHOTO_CACHE.glob("*.jpg"):
            if p.name not in keep:
                p.unlink(missing_ok=True); n += 1
    if SHEETS.exists():
        for p in SHEETS.glob("*.jpg"):
            if "-" not in p.stem:                       # old {id}.jpg sheets
                p.unlink(missing_ok=True); n += 1
    return n


def build_sheet(urls: list[str], dest: Path, first: int = 1) -> int:
    """Numbered grid of photos (numbers from `first`): 2×2, 3×2 or 3×3 tiles."""
    from PIL import Image, ImageDraw, ImageFont
    imgs = [im for im in (_tile(u) for u in urls) if im is not None]
    if not imgs:
        return 0
    n = len(imgs)
    cols, rows = (2, 2) if n <= 4 else (3, 2) if n <= 6 else (3, 3)
    sheet = Image.new("RGB", (cols * TILE_W, rows * TILE_H), (24, 24, 24))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 28)
    except OSError:
        font = ImageFont.load_default()
    for i, im in enumerate(imgs):
        x, y = (i % cols) * TILE_W, (i // cols) * TILE_H
        sheet.paste(im, (x + (TILE_W - im.width) // 2, y + (TILE_H - im.height) // 2))
        label = str(first + i)
        draw.rectangle([x + 6, y + 6, x + 22 + 16 * len(label), y + 42], fill=(0, 0, 0))
        draw.text((x + 15, y + 9), label, fill=(255, 255, 255), font=font)
    sheet.save(dest, "JPEG", quality=80)
    return n


def _build_sheets(item: dict, force: bool = False) -> int:
    """Every sheet of the listing (and its floor plan); returns how many
    were built now. item["n_photos"]: photos on its sheets."""
    made, shown = 0, 0
    for k, dest in enumerate(sheet_paths(item)):
        chunk = item["photos"][k * PER_SHEET:(k + 1) * PER_SHEET]
        if dest.exists() and not force:
            shown += len(chunk)
            continue
        got = build_sheet(chunk, dest, k * PER_SHEET + 1)
        if not got:                      # nothing downloaded: leave no empty sheet behind,
            break                        # and don't wait on the rest of a failing gallery
        shown += got
        made += 1
    plan = plan_path(item)
    if plan and (force or not plan.exists()):
        build_sheet(item["floorplans"][:4], plan)
        made += 1
    item["n_photos"] = shown
    return made


def _drop_sheets(item: dict) -> None:
    """Sheets are only needed for the reading: ~200 KB each, ~3 a listing."""
    for p in sheet_paths(item) + [plan_path(item)]:
        if p:
            p.unlink(missing_ok=True)


def cmd_sheets(args) -> None:
    """Build the queue's sheets; with args.deadline (epoch seconds) stop
    there — the listings left wait for the next reading (cmd_run reads only
    the ready ones), so a slow photo host can't hold a scanner's slot."""
    queue = json.loads(QUEUE.read_text())
    SHEETS.mkdir(parents=True, exist_ok=True)
    made = 0
    deadline = getattr(args, "deadline", None)
    for i, item in enumerate(queue, 1):
        if deadline and time.time() > deadline:
            print(f"  sheets: time's up after {i - 1}/{len(queue)} — the rest next time")
            break
        made += _build_sheets(item, args.force)
        if i % 10 == 0:
            print(f"  {i}/{len(queue)}")
    QUEUE.write_text(json.dumps(queue, ensure_ascii=False, indent=1))
    ok = sum(1 for it in queue if _sheets_ready(it))
    print(f"sheets: {ok}/{len(queue)} ready ({made} built now) in {SHEETS}")


# ── run (claude -p) ──────────────────────────────────────────────────────────
def _clean_env() -> dict:
    """claude -p with the CLI's own login — not the environment of a Claude
    Code session it might be started from."""
    import os
    keep = ("HOME", "PATH", "USER", "LANG", "TMPDIR", "SHELL")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    local_bin = str(Path.home() / ".local" / "bin")     # where the CLI installs itself
    if local_bin not in env.get("PATH", "").split(":"):
        env["PATH"] = env.get("PATH", "/usr/bin:/bin") + ":" + local_bin
    return env


def _ask_claude(msg: dict, system_prompt: str, model: str, effort: str = "low",
                timeout: float = 900) -> dict | None:
    """One user message (text + images) to `claude -p`, no tools, our own
    system prompt. stdin must stay open until the result arrives — the CLI
    stops reading as soon as it is closed."""
    p = subprocess.Popen(
        ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
         "--model", model, "--effort", effort, "--system-prompt", system_prompt, "--tools", "",
         # "--tools" only drops the built-in tools. Without this the CLI also
         # sends every tool of the account's connectors (Slack, HubSpot…) when
         # they answer in time: 600–800k tokens a call instead of ~50k, 23 of
         # 92 calls on 22–24 Dec 2026, "Prompt is too long" on one.
         "--strict-mcp-config",
         # Extended thinking roughly doubles the tokens for a fill-in-the-form
         # answer; the rubric does the reasoning.
         "--settings", json.dumps({"disableAllHooks": True, "alwaysThinkingEnabled": False}),
         "--no-session-persistence"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=_clean_env(), cwd=str(CACHE))
    result = None
    deadline = time.time() + timeout
    try:
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        for line in p.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "result":
                result = d
                break
            if time.time() > deadline:
                break
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
    if result is None:
        result = {"is_error": True, "result": (p.stderr.read() if p.stderr else "")[-500:] or "no result"}
    return result


def parse_answer(text: str) -> list[dict]:
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise ValueError("no JSON array in the answer")
    # strict=False: a note quoting the listing's description can carry a raw
    # line break inside a string. Then the slips seen in answers: a stray
    # ',"' before a closing brace (129900526, 2026-10-25), trailing commas.
    raw = m.group(0)
    try:
        return json.loads(raw, strict=False)
    except ValueError:
        fixed = re.sub(r',\s*"\s*([}\]])', r'\1', raw)
        fixed = re.sub(r',\s*([}\]])', r'\1', fixed)
        return json.loads(fixed, strict=False)


def _content(it: dict) -> list:
    """One listing in a message: its facts, every sheet, its floor plan."""
    ctx = {k: v for k, v in it.items() if k not in ("photos", "floorplans") and not k.startswith("_")}
    out = [{"type": "text", "text": "Listing: " + json.dumps(ctx, ensure_ascii=False)}]
    for p in sheet_paths(it):
        out.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                    "data": base64.b64encode(p.read_bytes()).decode()}})
    plan = plan_path(it)
    if plan and plan.exists():
        out.append({"type": "text", "text": "Floor plan of the same listing:"})
        out.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                    "data": base64.b64encode(plan.read_bytes()).decode()}})
    return out


def _batches(queue: list, max_listings: int, max_images: int = 18) -> list[list]:
    """Up to max_listings a call, fewer when they carry many sheets."""
    out, cur, imgs = [], [], 0
    for it in queue:
        n = len(sheet_paths(it)) + (1 if plan_path(it) else 0)
        if cur and (len(cur) >= max_listings or imgs + n > max_images):
            out.append(cur)
            cur, imgs = [], 0
        cur.append(it)
        imgs += n
    return out + ([cur] if cur else [])


def cmd_run(args) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor
    queue = json.loads(QUEUE.read_text())
    queue = [it for it in queue if _sheets_ready(it)]
    res = load_results()
    queue = [it for it in queue if res.get(it["id"], {}).get("fingerprint") != fingerprint(it["photos"])
             or outdated(res.get(it["id"]), it) or missed_words(res.get(it["id"]), it)
             or needs_bedrooms(res.get(it["id"]), it)]
    if args.limit:
        queue = queue[: args.limit]
    rubric = PROMPT.read_text() + calibration_text() + calibration_living()
    log = CACHE / "runs.jsonl"
    store_lock = threading.Lock()
    failed = []

    def one(n: int, batch: list) -> None:
        content = [c for it in batch for c in _content(it)]
        content.append({"type": "text", "text": f"Answer for these {len(batch)} listings, in order, as one JSON array."})
        msg = {"type": "user", "message": {"role": "user", "content": content},
               "parent_tool_use_id": None, "session_id": ""}
        t0 = time.time()
        result = _ask_claude(msg, rubric, args.model, args.effort)
        if not result or result.get("is_error"):
            print("claude -p failed:", (result or {}).get("result"))
            failed.append(n)
            return
        try:
            answers = parse_answer(result.get("result") or "")
        except ValueError as exc:
            print(f"batch {n}: {exc}")
            failed.append(n)
            return
        with store_lock:
            stored = _store(answers, batch, args.model)
            u = result.get("usage") or {}
            with log.open("a") as f:
                f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "model": args.model,
                                    "listings": len(batch), "stored": stored, "seconds": round(time.time() - t0),
                                    "usage": {k: u.get(k) for k in ("input_tokens", "cache_creation_input_tokens",
                                                                     "cache_read_input_tokens", "output_tokens")},
                                    "cost_equiv_usd": result.get("total_cost_usd")}) + "\n")
        with store_lock:
            progress["done"] += len(batch)
            progress["at"] = datetime.now().isoformat(timespec="seconds")
            PROGRESS.write_text(json.dumps(progress))
        for it in batch:
            _drop_sheets(it)
        print(f"batch {n}: {stored}/{len(batch)} stored · {round(time.time() - t0)} s · "
              f"in {u.get('input_tokens')}+{u.get('cache_creation_input_tokens')}+{u.get('cache_read_input_tokens')} "
              f"out {u.get('output_tokens')}", flush=True)

    batches = _batches(queue, args.batch)
    progress = {"total": len(queue), "done": 0, "started": datetime.now().isoformat(timespec="seconds")}
    PROGRESS.write_text(json.dumps(progress))
    # Calls in parallel (`workers`): the one-session re-read of 2026-10-25.
    with ThreadPoolExecutor(max_workers=max(1, getattr(args, "workers", 1))) as pool:
        list(pool.map(lambda nb: one(*nb), enumerate(batches, 1)))
    if failed and len(failed) == len(batches):
        raise SystemExit("claude -p failed")


# ── ingest / store ───────────────────────────────────────────────────────────
FIELDS = ("photos_usable", "rooms_seen", "bedrooms", "features", "tags", "condition", "kitchen", "bathroom", "renovation_era",
          "furnishing", "furniture_quality", "light", "space", "grade", "red_flags", "deal_check",
          "confidence", "note_it", "note_en", "living", "entrance", "wardrobes", "bathroom_window")
# The rubric's version: 2 (2026-10-18) added the 1–10 grade and the attic /
# no-bedroom / tiny-kitchen / rooms-not-shown flags, after the user's
# examples. Readings of an older version are re-read (focus areas and
# labelled listings first, after the unread ones — cmd_select).
RUBRIC_VERSION = 8
# 3 (2026-10-19): unseen rooms lower the confidence, not the grade (the user:
# "not shown is missing information, why penalise it"). Only v2 readings
# that flagged rooms_not_shown / few_photos are read again (1,374 of 1,803).
INFO_FLAGS = {"rooms_not_shown", "few_photos"}


# 4 (2026-10-25): every photo (was the first 9), the floor plan and the
# description when known, and "no bed in any photo" counts as no bedroom
# (Immobiliare 129426444: sofa in the living room, a desk in the "bedroom",
# read as "separate bedroom visible"). Every older reading is read again.


# 5 (2026-10-25): bedrooms counted only where a bed or the plan shows one,
# plus features the listing doesn't state (bathrooms, balcony, AC, kitchen
# type…) and up to 8 tags from a fixed list — what an agent or a surveyor
# points out (big living room, old windows, windowless bathroom, damp, plan
# not matching the photos…). Every older reading is read again.


def missed_words(r: dict | None, l: dict) -> bool:
    """Read before the listing's description or floor plan was known — they
    arrive with the night's page reads (129900526: "letto King" in the
    ingresso, written only in the description; read from photos alone as a
    real bedroom)."""
    if not r or r.get("by_user"):
        return False
    return bool((l.get("description") and not r.get("saw_text"))
                or (l.get("floorplans") and not r.get("saw_plan")))


def needs_bedrooms(r: dict | None, l: dict) -> bool:
    """Read before Sonnet counted bedrooms, for a flat of 3+ rooms whose site
    doesn't say how many (Idealista: 1,424 trilocali and up; 8 % of the
    trilocali that do say have one bedroom — id_37182070 was proposed to
    share as two)."""
    return bool(r) and not r.get("by_user") and "bedrooms" not in r \
        and (l.get("rooms") or 0) >= 3 and l.get("bedrooms") is None


# 6 (2026-12-13): no real living room — the only sofa in the kitchen, facing
# the units, or in the entrance — is "separate_living": false, tag
# small_living, flag no_living_room, grade 5 at most (the user, on a sofa
# bed a step from the fridge: "tu ci vivresti?"). Tried on 12 listings: the 3
# such flats went 7.5/7.5/5 → 5/5/4.5, open kitchens in real living rooms
# stayed within half a point. Read again: v5 readings of flats up to 60 m²
# with an open, eat-in or kitchenette kitchen, no big living room and a
# grade above 5 (507 live of 3,835) — not every reading.


def _may_lack_living(r: dict, l: dict | None) -> bool:
    f, tags = r.get("features") or {}, set(r.get("tags") or [])
    return (f.get("kitchen_type") in ("open", "kitchenette", "eat_in") and f.get("separate_living") is not False
            and "big_living" not in tags and (r.get("grade") or 0) > 5
            and (l is None or (l.get("sqm") or 0) <= 60))


# 7 (2026-12-13): the "living" checklist — where the kitchen is relative to
# the sofa (own_room / apart / in_living), the sitting area's size, its floor
# and windows — plus entrance and wardrobes; scoring.casa_vera() turns them
# into the user's "casa vera" yes / almost / no. Tried on the 6 flats the user
# judged plus their model flat: every verdict matched (a holistic 1–5 "home"
# grade had given 4 to nearly all). Read again: flats that fit the user's
# criteria (focus_areas.fits_criteria — zone A, then B): ~700 rentals, and
# since 2026-12-24 the sales too (~60 flats up to EUR 450,000).


# 8 (2026-12-24): the bathroom's window and a resin floor are answers of their
# own, and "far_end" stands between a kitchen apart and a sofa facing it.
# Read again only where one of them would lift the verdict: second_look().


def _wants_home_check(l: dict | None) -> bool:
    """A flat the user would live in. A queue item (no coordinates) was
    chosen by cmd_select already."""
    if l is None or "latitude" not in l:
        return True
    try:
        from focus_areas import fits_criteria
    except Exception:
        return False
    return fits_criteria(l)


def second_look(r: dict | None, l: dict | None = None) -> bool:
    """A reading that may be turning away a flat the user would want
    (2026-12-24, Casa.it 54633207: "perdiamo opportunità così"), read again
    once. Either it contradicts itself — graded 8 or more, yet a sofa facing
    the kitchen or a small living room — or it was never asked an answer (the
    bathroom's window, a resin floor, the kitchen at the far end) that would
    lift its verdict."""
    lv = (r or {}).get("living") or {}
    if not lv.get("kitchen") or r.get("by_user") or not _wants_home_check(l):
        return False
    from scoring import HOME_GRADE, casa_vera, home_answers
    if ((r.get("grade") or 0) >= HOME_GRADE and (lv["kitchen"] == "in_living" or lv.get("size") == "small")
            and (r.get("looks") or 1) < 2):
        return True
    if r.get("rubric", 1) >= 8:
        return False
    known = home_answers(r, l)
    best = {**known, "living": {**known["living"]}}
    if "bathroom_window" not in r:          # some rubric-7 readings of 24 Dec were asked these two
        if known.get("bathroom_window") is None:
            best["bathroom_window"] = True
        if best["living"].get("floor") == "other":
            best["living"]["floor"] = "resin"
    if lv["kitchen"] == "in_living":
        best["living"]["kitchen"] = "far_end"
    return casa_vera(best) != casa_vera(known)


def outdated(r: dict | None, l: dict | None = None) -> bool:
    """A reading the current rubric would answer differently."""
    if not r or r.get("by_user"):
        return False
    v = r.get("rubric", 1)
    return (v < 5 or (v < 6 and _may_lack_living(r, l))
            or (v < 7 and not r.get("living") and _wants_home_check(l)) or second_look(r, l))


def _store(answers: list[dict], batch: list[dict], model: str) -> int:
    res = load_results()
    by_id = {it["id"]: it for it in batch}
    n = 0
    for a in answers:
        lid = str(a.get("id", ""))
        it = by_id.get(lid)
        if not it:
            continue
        old, fp = res.get(lid) or {}, fingerprint(it["photos"])
        looks = (old.get("looks") or 1) + 1 if old.get("living") and old.get("fingerprint") == fp else 1
        res[lid] = {**{k: a.get(k) for k in FIELDS}, "fingerprint": fp, "looks": looks,
                    "n_photos": it.get("n_photos"), "model": model, "rubric": RUBRIC_VERSION,
                    "saw_text": bool(it.get("description")), "saw_plan": bool(it.get("floorplans")),
                    "read_at": datetime.now().isoformat(timespec="seconds")}
        n += 1
    save_results(res)
    return n


def cmd_ingest(args) -> None:
    queue = json.loads(QUEUE.read_text())
    answers = json.loads(Path(args.file).read_text())
    if isinstance(answers, dict):
        answers = answers.get("listings") or list(answers.values())
    print(f"stored {_store(answers, queue, args.model)} of {len(answers)}")


# ── report ───────────────────────────────────────────────────────────────────
def _stated(cond: str | None) -> int | None:
    c = (cond or "").lower()
    if "idealista" in c:
        return None
    for k, v in CONDITION_FROM_LISTING.items():
        if k in c:
            return v
    return None


def cmd_report(args) -> None:
    res = load_results()
    rows = {str(l["id"]): l for l in load_listings()}
    pairs, deal, flags, conf = [], {}, {}, {}
    for lid, r in res.items():
        l = rows.get(lid)
        if not l:
            continue
        deal[r.get("deal_check")] = deal.get(r.get("deal_check"), 0) + 1
        conf[r.get("confidence")] = conf.get(r.get("confidence"), 0) + 1
        for f in r.get("red_flags") or []:
            flags[f] = flags.get(f, 0) + 1
        s = _stated(l.get("condition"))
        if s is not None and isinstance(r.get("condition"), (int, float)):
            pairs.append((s, r["condition"], lid))
    print(f"read: {len(res)} listings")
    print("deal check:", deal)
    print("confidence:", conf)
    print("red flags:", dict(sorted(flags.items(), key=lambda x: -x[1])))
    if pairs:
        exact = sum(1 for s, p, _ in pairs if s == p)
        near = sum(1 for s, p, _ in pairs if abs(s - p) <= 1)
        mean = sum(p - s for s, p, _ in pairs) / len(pairs)
        print(f"vs stated condition ({len(pairs)} listings): exact {exact} ({exact / len(pairs):.0%}), "
              f"within 1 {near} ({near / len(pairs):.0%}), photo − stated {mean:+.2f} on average")
        worse = [lid for s, p, lid in pairs if p <= s - 2]
        if worse:
            print("photos clearly worse than stated:", ", ".join(worse))


# ── Nightly ──────────────────────────────────────────────────────────────────
# The exact model, not the CLI's "sonnet" alias, which still meant 5.5 on
# 2026-12-24 (CLI 2.1.346). Both read the same 28 flats for sale that day: 7
# "casa vera" verdicts differed and 5.6 was right on 6 of them (kitchen apart
# or in the living room, size of the living room), for ~60 % more usage.
MODEL = "claude-sonnet-5-6"
NIGHTLY_MAX = 40        # listings per call (5 claude calls; ~2k tokens each)
# The daemons read photos between slots: at most this long downloading them
# (2026-12-13: 64 min for 10 Idealista listings delayed the slot by 41 min).
SHEETS_MAX_SEC = 600
# Listings read per day, all callers together: claude -p draws on the user's
# weekly plan (2026-10-25: 40 % of the week used, "split it up"). New and
# changed listings come first (cmd_select), re-reads after.
DAILY_MAX = 150
# One-off budgets by date, e.g. {"2026-10-26": 1500} (the user's call).
BUDGET_OVERRIDE = CACHE / "budget_override.json"
# The last readings of each day's budget are kept for listings never read
# (or whose photos changed): re-reads under a newer rubric stop this many
# short of it. 2026-12-14: re-reads used all 500 by 06:00, and the 12 flats
# for the user's criteria that came in during the day waited until the next.
RESERVE_NEW = 100
# ...and the last RESERVE_CRITERIA of it for flats fitting the user's
# criteria (focus_areas.json): everything else stops that many short.
# 16-20/12: 33 such flats came in (~7 a day), 5 of them waited 13-20 h,
# mostly for the next day's budget.
RESERVE_CRITERIA = 30


def daily_max(day: str | None = None) -> int:
    day = day or datetime.now().date().isoformat()
    try:
        return int(json.loads(BUDGET_OVERRIDE.read_text()).get(day, DAILY_MAX))
    except (OSError, ValueError, TypeError):
        return DAILY_MAX


def status() -> dict:
    """For the dashboard (Tools → photo reading): today's count against the
    budget, what's queued, a reading in progress, the cache."""
    import fcntl
    rows, done = load_listings(), load_results()
    top = [l for l in rows if is_top(l, MIN_SCORE, True) and len(photo_urls(l)) >= MIN_PHOTOS]
    new = sum(1 for l in top if done.get(str(l["id"]), {}).get("fingerprint") != fingerprint(photo_urls(l)))
    again = sum(1 for l in top if done.get(str(l["id"]), {}).get("fingerprint") == fingerprint(photo_urls(l))
                and (outdated(done.get(str(l["id"])), l) or missed_words(done.get(str(l["id"])), l)
                     or needs_bedrooms(done.get(str(l["id"])), l)))
    busy = False
    try:
        with open(CACHE / ".reading.lock", "w") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        busy = True
    except OSError:
        pass
    try:
        prog = json.loads(PROGRESS.read_text())
    except (OSError, ValueError):
        prog = None
    last = max((r.get("read_at") or "" for r in done.values() if not r.get("by_user")), default="")
    return {"today": read_today(), "budget": daily_max(), "queued_new": new, "queued_again": again,
            "busy": busy, "progress": prog if busy else None, "last_read": last or None,
            "cached_photos": sum(1 for _ in PHOTO_CACHE.glob("*.jpg")) if PHOTO_CACHE.exists() else 0,
            "readable": len(top)}


def read_today() -> int:
    today = datetime.now().date().isoformat()
    return sum(1 for r in load_results().values()
               if not r.get("by_user") and str(r.get("read_at") or "").startswith(today))


def keep_reserve(queue: list, limit: int, rereads_left: int, others_left: int | None = None) -> list:
    """The first `limit` queue entries, in order, with at most
    `rereads_left` re-reads (a stored reading of the same photos) among
    them, and at most `others_left` entries not for the user's criteria
    ("_criteria", set by cmd_select): new and changed listings keep
    RESERVE_NEW of the budget, the user's flats RESERVE_CRITERIA."""
    done = load_results()
    out, rereads = [], max(0, rereads_left)
    others = None if others_left is None else max(0, others_left)
    for e in queue:
        if len(out) >= limit:
            break
        mine = bool(e.get("_criteria"))
        if not mine and others is not None and others <= 0:
            continue
        if done.get(str(e.get("id")), {}).get("fingerprint") == fingerprint(e.get("photos") or []):
            if rereads <= 0:
                continue
            rereads -= 1
        if not mine and others is not None:
            others -= 1
        out.append(e)
    return out


def nightly(log=print, limit: int = NIGHTLY_MAX) -> int:
    """Queue score ≥ MIN_SCORE + Hidden Gems not read yet (or whose photos
    changed), best first, and read up to `limit`. Only those get a sheet:
    at 80 the queue held ~630 listings (~5.7k photo downloads). Returns how
    many answers were stored. Never raises — a failed login or a network
    hiccup just skips this call."""
    import fcntl
    import types
    # One reading at a time (the Idealista daemon after each slot, a manual
    # run): two would pick the same unread listings and pay for both.
    CACHE.mkdir(exist_ok=True)
    lock = open(CACHE / ".reading.lock", "w")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("[photos] another reading is running — skipped")
        lock.close()
        return 0
    try:
        # Once a day: drop cached photos of listings gone since.
        mark = CACHE / ".pruned"
        if not mark.exists() or time.time() - mark.stat().st_mtime > 86400:
            removed = prune_photo_cache()
            mark.touch()
            if removed:
                log(f"[photos] cache: {removed} old photos removed")
        left = daily_max() - read_today()
        if left <= 0:
            log(f"[photos] daily budget used ({daily_max()}) — next reading tomorrow")
            return 0
        limit = min(limit, left)
        before = len(load_results())
        cmd_select(types.SimpleNamespace(pilot=None, seed=7, min_score=MIN_SCORE, gems=True))
        queue = json.loads(QUEUE.read_text())
        left_today = daily_max() - read_today()
        queue = keep_reserve(queue, limit, left_today - RESERVE_NEW, left_today - RESERVE_CRITERIA)
        if not queue:
            log(f"[photos] the last {RESERVE_CRITERIA} of the budget wait for flats fitting your "
                f"criteria, re-reads stop {RESERVE_NEW} short; nothing to read now")
            return 0
        QUEUE.write_text(json.dumps(queue, ensure_ascii=False, indent=1))
        cmd_sheets(types.SimpleNamespace(force=False, deadline=time.time() + SHEETS_MAX_SEC))
        cmd_run(types.SimpleNamespace(model=MODEL, batch=8, limit=limit, effort="low"))
        stored = len(load_results()) - before
        log(f"[photos] read {stored} listing(s)")
        return max(stored, 0)
    except SystemExit as exc:          # cmd_run exits on a failed claude -p call
        log(f"[photos] skipped: {exc}")
    except Exception as exc:
        log(f"[photos] skipped: {type(exc).__name__}: {exc}")
    finally:
        lock.close()
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select"); s.add_argument("--pilot", type=int); s.add_argument("--seed", type=int, default=7)
    s.add_argument("--min-score", type=int, default=MIN_SCORE); s.add_argument("--gems", action="store_true",
                   help="also every Hidden Gem below the score bar")
    s = sub.add_parser("sheets"); s.add_argument("--force", action="store_true")
    s = sub.add_parser("run"); s.add_argument("--model", default=MODEL); s.add_argument("--batch", type=int, default=8)
    s.add_argument("--effort", default="low")
    s.add_argument("--limit", type=int); s.add_argument("--workers", type=int, default=1)
    s = sub.add_parser("ingest"); s.add_argument("file"); s.add_argument("--model", default="session")
    sub.add_parser("report")
    args = ap.parse_args()
    {"select": cmd_select, "sheets": cmd_sheets, "run": cmd_run, "ingest": cmd_ingest,
     "report": cmd_report}[args.cmd](args)


if __name__ == "__main__":
    main()
