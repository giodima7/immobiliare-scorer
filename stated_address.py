"""The flat's street and house number, read from the ad's own words.

2026-12-24, id_37778859: Idealista hides the address of some ads and shows
only its zone ("Corso Genova, Milano" — "Bilocale a Corso Genova"). The
geocoder took the zone for the street and pinned its middle, 2 minutes from
Conca del Naviglio, and the flat was recommended to the user for it; the
first line of the description says "Viale Papiniano 49", 330 m away.

place_stated() looks for a street with its house number in the description
of every ad whose site gives no number, checks it against the Comune's
house-number index (geo_index) and moves the pin there. What isn't the
flat's address is left out:
- a number the index doesn't have on that street ("tram 1 e 16 di Corso
  Sempione e bus 43", "Via Palestro a 15 [minuti]", "Via Torino 80 mq");
- an agency's own address: it comes back in ads of three different streets,
  follows "agenzia", "sede", "contatti"…, or is followed by a postcode or a
  telephone;
- a place named for being near ("a due passi da Via Torino 12");
- another street more than OTHER_STREET_M from the pin, a house number more
  than geo_index.FAR_PIN_KM from the neighbourhood the site names;
- two different addresses: none is taken.

The same goes for a number the site gives in a form the geocoder didn't read
("Via Cenisio, 76 /7", geo_index._NUMBER): those pins sat on the street's
middle too.
"""
from __future__ import annotations

import re

import geo_index as gi

OTHER_STREET_M = 1500       # the ad names another street than its site: this close at most
AGENCY_STREETS = 3          # an address in ads of this many different streets is the agency's
RENAME_M = 300              # moved further than this on another street: neighbourhood read again
UNREAD_M = 50               # a number the geocoder didn't read: the pin is this far from it
# Rows placed from their own text already, by fetch_subito.
SKIP_SOURCES = {"subito"}

_TYPE = (r"(?:via|viale|v\.le|corso|c\.so|piazza|p\.zza|p\.za|piazzale|p\.le|piazzetta|largo|l\.go|ripa|alzaia|"
         r"bastioni|foro|vicolo|passaggio|strada)")
_WORD = r"(?:[^\W\d_]\.|[^\W\d_][^\W\d_'’]*(?:['’][^\W\d_]+)?['’]?)"
_ADDRESS = re.compile(
    rf"\b(?P<street>{_TYPE}\s+{_WORD}(?:\s*{_WORD}){{0,4}}?)"
    r"(?:\s*,\s*|\s+)(?:(?:al\s+)?(?:civico|numero|num\.|nr\.?|n[.°º]{0,2})\s*)?"
    r"(?P<num>\d{1,3}(?:\s?/\s?[A-Za-z]\b|[A-Za-z]\b)?)"
    r"(?!\d|[.,:]\d|\s*(?:mq|m²|m2|mt|metri|km|min|minuti|€|euro|locali|vani|passi|fermate|°|º|[%’'])"
    r"|\s*(?:piano|posti|anni|appartament\w+|unit)\b)", re.I)
# Words no street name goes through: the number after them is something else's.
_NOT_NAME = {"a", "ad", "e", "ed", "in", "con", "su", "per", "tra", "fra", "bus", "tram", "metro", "mm", "linea",
             "linee", "fermata", "zona", "angolo", "ang", "milano", "piano", "circa", "oltre", "dista", "minuti",
             "al", "alla", "ai", "dal", "dalla", "bilocale", "trilocale", "appartamento", "posto", "si", "ci"}
_NEAR = re.compile(r"\b(?:vicin\w+|pass[oi]|distan\w+|dista|adiacen\w+|fermat\w+|metro|angolo|ang\.|minut\w+|metri|pressi|"
                   r"tra|fra|fronte|raggiung\w+|collega\w+|parallel\w+|travers\w+|dietro|accanto|altezza)\W+"
                   r"(?:\w+\W+){0,3}$", re.I)
_AGENCY = re.compile(r"agenzi[ae]|immobili(?:ar\w*)?\b|\bstudio\b|gruppo|uffici\w*|filial[ei]|\bsed[ei]\b|contatt\w+|\btel\b|"
                     r"s\.? ?r\.? ?l|s\.a\.s|real estate|tempocasa|gabetti|tecnocasa|recapiti|affiliat\w+|franchis\w+|"
                     r"consulenz\w+|appuntament\w+|ci trov\w+|venite|siamo\b", re.I)
_AFTER = re.compile(r"^\W{0,4}(?:\(?\d{5}\b|tel\b|t\.\s|propone\b|milano\W{1,4}(?:tel|\d{2,}|t\.|visit))", re.I)

_memo: dict = {}


def _lookup(address: str):
    if address not in _memo:
        hit, key = gi.lookup(address), gi.street_key(address)
        num = gi.split_address(address)[1] or ""
        # "49/A" the index doesn't have → the building's plain number.
        if hit and hit[2] == "near" and re.search(r"[A-Z]$", num):
            hit = gi.lookup(re.sub(r"\s*/?\s*[A-Za-z]$", "", address))
        _memo[address] = (hit, key) if hit and hit[2] == "civico" else None
    return _memo[address]


def _found(text: str) -> list:
    """[(start, end, street key, number, lat, lon, street as written)]: the
    addresses of `text` the index has, house number included."""
    out = []
    for m in _ADDRESS.finditer(text):
        words = re.findall(r"[^\W\d_]+", m.group("street"))[1:]
        if any(w.lower() in _NOT_NAME for w in words):
            continue
        num = re.sub(r"\s", "", m.group("num"))
        got = _lookup(f"{m.group('street')} {num}")
        if got:
            (lat, lon, _), key = got
            out.append((m.start(), m.end(), key, num.upper(), lat, lon, m.group("street")))
    return out


def site_number(l: dict) -> bool:
    """The site itself gives a house number: in the address, or (Immobiliare)
    in the title only."""
    return bool(gi.split_address(l.get("address") or "")[1]
                or re.search(rf"\b{_TYPE}\s[^,\d]{{2,45}}\s\d{{1,3}}\b", l.get("title") or "", re.I))


_ODD_NUMBER = re.compile(r"\d\s*[/-]\s*\d|\d\s+\d")


def _unread_number(l: dict):
    """The site's own house number, written in a form split_address() didn't
    read before and still pinned elsewhere → find()'s tuple, or None."""
    address = l.get("address") or ""
    if (l.get("geo_precision") or not str(l.get("source")).startswith("idealista") and l.get("source") != "casait"
            or not _ODD_NUMBER.search(address) or not l.get("latitude") or not l.get("longitude")):
        return None
    hit, key = gi.lookup(address), gi.street_key(address)
    if not hit or hit[2] != "civico":
        return None
    m = gi._km((float(l["latitude"]), float(l["longitude"])), hit[:2]) * 1000
    return (l, key, None, hit[0], hit[1], m, True, "") if m > UNREAD_M else None


def _own_street(l: dict):
    return gi.street_key(l.get("address") or "") or (l.get("address") or "").strip().lower() or str(l.get("id"))


def find(rows: list) -> list:
    """[(row, street key, number, lat, lon, metres moved or None, same
    street?, street as written)] for the rows whose text gives the address
    their site doesn't
    (number None: the site gives it, the geocoder hadn't read it)."""
    texts = {}
    streets: dict = {}
    for l in rows:
        d = l.get("description")
        if not d or l.get("is_stale"):
            continue
        f = _found(d)
        if f:
            texts[id(l)] = f
            for x in f:
                streets.setdefault(x[2:4], set()).add(_own_street(l))
    centres = gi.zone_centres(rows)
    out = []
    for l in rows:
        f = texts.get(id(l))
        if l.get("is_stale") or l.get("source") in SKIP_SOURCES:
            continue
        if site_number(l):
            unread = _unread_number(l)
            if unread:
                out.append(unread)
            continue
        if not f:
            continue
        d, own = l["description"], gi.street_key(l.get("address") or "")
        pin = (float(l["latitude"]), float(l["longitude"])) if l.get("latitude") and l.get("longitude") else None
        # A zone the site names like a street ("Bilocale a Corso Genova") is
        # no street: the zone's name in the text is held to the same rules.
        ok = {}
        for start, end, key, num, lat, lon, written in f:
            if len(streets[(key, num)]) >= AGENCY_STREETS:
                continue
            same = key == own
            m = gi._km(pin, (lat, lon)) * 1000 if pin else None
            if not same:
                if (_NEAR.search(d[max(0, start - 45):start]) or _AGENCY.search(d[max(0, start - 90):start])
                        or _AFTER.search(d[end:end + 30]) or m is None or m > OTHER_STREET_M):
                    continue
            c = centres.get(l.get("neighbourhood") or "")
            if same and c and gi._km((lat, lon), c) > gi.FAR_PIN_KM:
                continue
            ok[(key, num)] = (l, key, num, lat, lon, m, same, written)
        if len(ok) == 1:
            out.append(next(iter(ok.values())))
    return out


_SMALL = {"di", "del", "della", "dei", "degli", "delle", "dello", "da", "de", "d", "e"}


def _name(key: str, written: str) -> str:
    """The street as the ad writes it when that is its full name ("Corso di
    Porta Ticinese": the index's key drops the "di"), else the index's."""
    s = written if gi.norm_street(written) == key else key
    return re.sub(r"[^\W\d_]+", lambda m: m.group(0).lower() if m.group(0).lower() in _SMALL
                  else m.group(0).capitalize(), re.sub(r"\s+", " ", s.strip()))


def place_stated(rows: list, pool: list) -> int:
    """Address, pin, OMI zone and nearby places of the rows find() returns,
    also in the enrichment cache: the scans merge it over what they parse, so
    the site's vaguer address doesn't come back. `site_address` keeps what
    the site says. Returns the rows placed."""
    if not gi.available():
        return 0
    found = find(rows)
    if not found:
        return 0
    from enrich_geo import enrich_batch
    from fetch_subito import settle_places
    import enrichment_cache as ec
    renamed = []
    for l, key, num, lat, lon, moved, same, written in found:
        l.update(latitude=lat, longitude=lon, geo_precision="civico")
        if num:
            address = f"{_name(key, written)} {num}, Milano"
            l.update(site_address=l.get("address"), address=address, place_from_text=address)
        for k in gi.GEO_DERIVED:
            l[k] = None
        if not same and (moved or 0) > RENAME_M:
            l["neighbourhood"] = None
            renamed.append(l)
    done = [f[0] for f in found]
    ec.load()
    geo = enrich_batch(done)
    for l, g in zip(done, geo):
        l.update({k: v for k, v in g.items() if v is not None})
    if renamed:
        settle_places(renamed, pool, source=None)
    keep = ("latitude", "longitude", "geo_precision", "place_from_text", "site_address", "neighbourhood", "address")
    ec.bulk_save([(l.get("source") or "immobiliare", l["id"],
                   {**{k: v for k, v in g.items() if v is not None}, **{k: l[k] for k in keep if l.get(k) is not None}})
                  for l, g in zip(done, geo)])
    print(f"  [place] {len(done)} ads placed at their house number, "
          f"{sum(1 for f in found if (f[5] or 0) > 150)} of them more than 150 m away", flush=True)
    return len(done)
