// ── Sales (compravendita) ────────────────────────────────────────────────────
// Listings for sale in the areas the user picked (sales_scan.py →
// milano_sales_latest.json locally, listing_type "sale" on Supabase). Same
// layout as Rentals: the filter bar (#saleFilterBar, built like #filterBar),
// removable chips with the count, cards, and Details in #listingModal. Each
// card: price and €/m² against nearby sales (comps_sale_delta_pct), the rent
// the flat would fetch and the gross yield (estimated from the rentals we
// hold), and the mortgage payment for the down payment / rate / years set in
// "More filters". Which areas are read: Tools → Areas for sale.

let ALL_SALE = [];                 // Milan
let ALL_SEA = [];                  // La Maddalena (sea_sales.py), loaded when picked
const _saleLoads = {};             // place → the load in progress
let _saleAreaMsd = null;
const _SALE_AREA_ITEMS = [];       // neighbourhoods of the loaded sales, most listings first
// Where: Milan, or La Maddalena (2026-12-24, the user: a summer place, only to
// buy). `since` = the first sweep: nothing is "new" that day.
const SALE_PLACES = { milano: { since: '2026-10-18' }, la_maddalena: { since: '2026-12-25' } };
let salePlace = Storage.get('salePlace', 'milano') in SALE_PLACES ? Storage.get('salePlace', 'milano') : 'milano';
const isSea = l => l?.city === 'la_maddalena';
const atSea = () => salePlace === 'la_maddalena';
const allSaleRows = () => [...ALL_SALE, ...ALL_SEA];
// What the tab (and the Map on sales) works on: the picked place — or, on a
// shared collection's link, both.
const saleRows = () => window.sharedCollection?.kind === 'sale' ? allSaleRows() : atSea() ? ALL_SEA : ALL_SALE;
const _saleSince = l => SALE_PLACES[isSea(l) ? 'la_maddalena' : 'milano'].since;

function setSalePlace(place) {
  if (!(place in SALE_PLACES) || place === salePlace) return;
  salePlace = place;
  Storage.set('salePlace', place);
  _saleIdQuery = '';
  _toggleSalePanel(null);
  _setSaleAreaItems();
  if (saleRows().length) renderSales(); else loadSales();
}

// Beaches and the ferry landing (la_maddalena_sea.json, from OpenStreetMap).
let _SEA = null;
async function _loadSea() {
  if (_SEA) return;
  try { _SEA = await fetch('la_maddalena_sea.json', { cache: 'no-cache' }).then(r => r.ok ? r.json() : null); } catch { /* no distances */ }
}
function _metresTo(l, p) {
  const r = Math.PI / 180, x = (p.lng - l.longitude) * r * Math.cos((+l.latitude + p.lat) / 2 * r);
  return 6371000 * Math.hypot(x, (p.lat - l.latitude) * r);
}
// {port, beach} in straight-line metres, and the beach's name when it has one.
function seaDistances(l) {
  if (!_SEA || !l.latitude || !l.longitude) return null;
  const near = _SEA.beaches.map(b => ({ b, m: _metresTo(l, b) })).sort((a, b) => a.m - b.m)[0];
  return { port: _metresTo(l, _SEA.port), beach: near.m, beachName: near.b.name };
}
// "12 min" on foot (the zones' own detour and pace), "2,4 km" past half an hour.
function _seaWalk(m) {
  const way = m * (MY_CORE?.detour || 1.3), min = Math.max(1, Math.round(way / (MY_CORE?.m_per_min || 80)));
  return min <= 30 ? t('card.min', { n: min }) : `${fmt1(way / 1000)} km`;
}
// The card's bottom row: beach and ferry, where Milan has the metro.
function _seaFootHtml(l) {
  const d = seaDistances(l);
  if (!d) return '';
  const about = placeKind(l) === 'exact' ? '' : '~';
  const one = (ic, m, k) => `<span class="foot-sea" title="${escapeHtml(t(k, { d: about + _seaWalk(m) }))}">${icon(ic)}${escapeHtml(about + _seaWalk(m))}</span>`;
  return one('beach', d.beach, 'sea.beach_tip') + one('anchor', d.port, 'sea.port_tip');
}

const SALE_DEFAULTS = { areas: [], maxPrice: 0, minRooms: 0, minSqm: 0, deal: '', sort: 'score',
                        down: 20, rate: 3.5, years: 25, condition: '', listed: '', source: '',
                        minFloor: '', maxMetro: '', minEnergy: '', minPhoto: '',
                        must: [], includeUnknown: false, minScore: 0, myZones: '' };
// Find by ID: looking for one flat, not a standing filter — not saved.
let _saleIdQuery = '';
// The Must-haves that make sense for a flat to buy (filters.js, loaded later).
const _saleMusts = () => (atSea() ? SEA_MUST_KEYS : SALE_MUST_KEYS).map(k => RENT_MUST_BY_KEY[k]);

// La Maddalena keeps its own filters; the mortgage terms are the same everywhere.
function saleFilters() {
  const milan = Storage.get('saleFilters', {}) || {};
  const { down = SALE_DEFAULTS.down, rate = SALE_DEFAULTS.rate, years = SALE_DEFAULTS.years } = milan;
  const f = Object.assign({}, SALE_DEFAULTS, atSea() ? { ...(Storage.get('saleFiltersSea', {}) || {}), down, rate, years, myZones: '' } : milan);
  if (!Array.isArray(f.areas)) f.areas = [];
  if (!Array.isArray(f.must)) f.must = [];
  delete f.area;                    // the old "my areas" switch
  if (typeof zoneScopeOf === 'function') f.myZones = zoneScopeOf(f.myZones);   // '' · 'ab' · 'a' (true before 2026-12-13)
  return f;
}
function _storeSaleFilters(f) {
  if (!atSea()) { Storage.set('saleFilters', f); return; }
  const { down, rate, years, ...rest } = f;
  Storage.set('saleFiltersSea', rest);
  Storage.set('saleFilters', { ...(Storage.get('saleFilters', {}) || {}), down, rate, years });
}
function _setSaleFilters(patch) {
  _storeSaleFilters(Object.assign(saleFilters(), patch));
  renderSales();
}

// Down payment: every euro of the For-you savings past the reserve and the
// purchase costs goes in, never under the minimum % (2026-10-30, the user:
// "più aumento il cash e maggiore è l'anticipo"). With no savings set, the
// minimum % alone.
function saleDown(price, f, p = typeof fyProfile === 'function' ? fyProfile() : null) {
  const min = price * (Number(f.down) || 0) / 100;
  if (!p || !(p.cash > 0)) return min;
  const free = p.cash - (Number(p.reserve) || 0) - price * (Number(p.costs) || 0) / 100;
  return Math.min(price, Math.max(min, free));
}

// Monthly payment of a fixed-rate loan for (price − down payment).
function mortgagePayment(price, f, p) {
  const loan = price - saleDown(price, f, p);
  const n = (Number(f.years) || 25) * 12, r = (Number(f.rate) || 0) / 100 / 12;
  if (!loan || !n) return 0;
  return r ? loan * r / (1 - Math.pow(1 + r, -n)) : loan / n;
}
const _round10 = v => Math.round(v / 10) * 10;

function loadSales(place = null) {
  if (!place) {
    if (window.sharedCollection?.kind !== 'sale') return loadSales(salePlace);
    return Promise.all(Object.keys(SALE_PLACES).map(loadSales));     // a shared link may hold both
  }
  if (!_saleLoads[place]) {
    _saleLoads[place] = _loadSalesNow(place).finally(() => { delete _saleLoads[place]; });
    renderSales();
  }
  return _saleLoads[place];
}

async function _loadSalesNow(place) {
  const sea = place === 'la_maddalena' ? _loadSea() : null;
  let raw = null;
  await LIVE_KNOWN;
  if (IS_LIVE) {
    try {
      const resp = await fetch('/sales?city=' + place);
      if (resp.ok) raw = await resp.json();
    } catch { /* fall through to Supabase */ }
  }
  if ((!raw || !raw.length) && typeof SupabaseClient !== 'undefined' && SupabaseClient.configured) {
    raw = await SupabaseClient.fetchAll('sale', { city: place });
  }
  await sea;
  // Same flat on both sites → one card (the dashboard's own dedup, by price).
  const rows = _dedupListings((raw || []).filter(l => !l.is_stale && !l.excluded && !l._excluded && !l.is_auction
                                                    && !l.is_nuda_proprieta && l.price), false);
  if (place === 'la_maddalena') { for (const l of rows) l.city = place; ALL_SEA = rows; } else ALL_SALE = rows;
  _setSaleAreaItems();
  delete _saleLoads[place];
  renderSales();
  if (typeof activeTab !== 'undefined' && activeTab === 'foryou' && typeof renderForYou === 'function') renderForYou();
}

function _setSaleAreaItems() {
  const n = {};
  for (const l of saleRows()) if (l.neighbourhood) n[l.neighbourhood] = (n[l.neighbourhood] || 0) + 1;
  _SALE_AREA_ITEMS.splice(0, _SALE_AREA_ITEMS.length,
    ...Object.entries(n).sort((a, b) => b[1] - a[1]).map(([k, c]) => ({ key: k, label: `${k} · ${fmt(c)}` })));
}

// ── Filter bar ───────────────────────────────────────────────────────────────
// Wired on the first render (the markup is static in index.html).
function _initSaleBar() {
  if (_saleAreaMsd || !document.getElementById('saleAreaWrap')) return;
  const el = id => document.getElementById(id);
  _saleAreaMsd = buildMultiSelect({
    wrapId: 'saleAreaWrap', triggerId: 'saleAreaTrigger', panelId: 'saleAreaPanel',
    searchId: 'saleAreaSearch', listId: 'saleAreaList', clearId: 'saleAreaClear', doneId: 'saleAreaDone',
    items: _SALE_AREA_ITEMS, onChange: areas => _setSaleFilters({ areas }),
  });
  let timer = null;
  const num = (id, key) => el(id)?.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(() => _setSaleFilters({ [key]: Number(el(id).value) || 0 }), 300);
  });
  num('sMaxPrice', 'maxPrice'); num('sMinRooms', 'minRooms'); num('sMinSqm', 'minSqm');
  num('sDown', 'down'); num('sRate', 'rate'); num('sYears', 'years'); num('sMinScore', 'minScore');
  el('sIdSearch')?.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(() => { _saleIdQuery = el('sIdSearch').value.trim().toLowerCase(); renderSales(); }, 250);
  });
  el('sMustGrid')?.addEventListener('click', e => {
    const chip = e.target.closest('[data-must]');
    if (chip) _toggleSaleMust(chip.dataset.must);
  });
  el('sIncludeUnknown')?.addEventListener('change', e => _setSaleFilters({ includeUnknown: e.target.checked }));
  el('sHideRinghiera')?.addEventListener('change', e => {
    if (e.target.checked !== saleFilters().must.includes('no_ringhiera')) _toggleSaleMust('no_ringhiera');
  });
  el('sMustBtn')?.addEventListener('click', e => { e.stopPropagation(); _toggleSalePanel('must'); });
  el('sMyZones')?.addEventListener('click', () => _setSaleFilters({ myZones: nextZoneScope(saleFilters().myZones, 'mz') }));
  el('sZoneA')?.addEventListener('click', () => _setSaleFilters({ myZones: nextZoneScope(saleFilters().myZones, 'a') }));
  document.addEventListener('keydown', e => { if (e.key === 'Escape') _toggleSalePanel(null); });
  el('sSortSelect')?.addEventListener('change', e => _setSaleFilters({ sort: e.target.value }));
  el('sCondition')?.addEventListener('change', e => _setSaleFilters({ condition: e.target.value }));
  el('sListed')?.addEventListener('change', e => _setSaleFilters({ listed: e.target.value }));
  el('sMinFloor')?.addEventListener('change', e => _setSaleFilters({ minFloor: e.target.value }));
  el('sMaxMetro')?.addEventListener('change', e => _setSaleFilters({ maxMetro: e.target.value }));
  el('sMinEnergy')?.addEventListener('change', e => _setSaleFilters({ minEnergy: e.target.value }));
  el('sMinPhoto')?.addEventListener('change', e => _setSaleFilters({ minPhoto: e.target.value }));
  document.querySelectorAll('#sPlace [data-splace]').forEach(b =>
    b.addEventListener('click', () => setSalePlace(b.dataset.splace)));
  document.querySelectorAll('#sDealFilter [data-sdeal]').forEach(b =>
    b.addEventListener('click', () => _setSaleFilters({ deal: b.dataset.sdeal })));
  document.querySelectorAll('#sSourceFilter [data-ssource]').forEach(b =>
    b.addEventListener('click', () => _setSaleFilters({ source: b.dataset.ssource })));
  el('sMoreBtn')?.addEventListener('click', e => { e.stopPropagation(); _toggleSalePanel('more'); });
  el('sMoreDone')?.addEventListener('click', () => _toggleSalePanel(null));
  el('sBtnReset')?.addEventListener('click', () => _clearSaleFilter('all'));
  el('sActiveChips')?.addEventListener('click', e => {
    const b = e.target.closest('[data-sclear]');
    if (b) _clearSaleFilter(b.dataset.sclear);
    const ss = e.target.closest('[data-ss-menu]');
    if (ss) { e.stopPropagation(); openSavedSearchMenu(ss, 'sale'); }
  });
  document.addEventListener('click', e => {
    // A must-have tile re-renders while handling its own click: detached target.
    if (e.target.isConnected && !e.target.closest('#saleFilterBar') && !e.target.closest('.msd-panel')) _toggleSalePanel(null);
  });
}

// Must-haves / More filters: one panel open at a time (as Rentals).
function _toggleSalePanel(which) {
  for (const [k, id] of [['must', 'sMustPanel'], ['more', 'sMorePanel']]) {
    const p = document.getElementById(id);
    if (!p) continue;
    const show = k === which && p.hidden;
    p.hidden = !show;
    document.getElementById(k === 'must' ? 'sMustBtn' : 'sMoreBtn')?.setAttribute('aria-expanded', String(show));
  }
}

function _toggleSaleMust(key) {
  const must = saleFilters().must;
  _setSaleFilters({ must: must.includes(key) ? must.filter(k => k !== key) : [...must, key] });
}

// Inputs, segments and badges from the saved filters (a reload, a chip ×).
function _syncSaleBar(f) {
  // Not while typing in it; an unset filter (0) shows its placeholder.
  const set = (id, v) => { const e = document.getElementById(id); if (e && document.activeElement !== e) e.value = v ?? ''; };
  set('sMaxPrice', f.maxPrice || ''); set('sMinRooms', f.minRooms || ''); set('sMinSqm', f.minSqm || '');
  set('sDown', f.down); set('sRate', f.rate); set('sYears', f.years);
  set('sSortSelect', f.sort); set('sCondition', f.condition); set('sListed', f.listed);
  set('sMinFloor', f.minFloor); set('sMaxMetro', f.maxMetro); set('sMinEnergy', f.minEnergy); set('sMinPhoto', f.minPhoto);
  set('sMinScore', f.minScore || ''); set('sIdSearch', _saleIdQuery);
  const inc = document.getElementById('sIncludeUnknown'); if (inc) inc.checked = !!f.includeUnknown;
  const ring = document.getElementById('sHideRinghiera'); if (ring) ring.checked = f.must.includes('no_ringhiera');
  syncZoneScopeUi(f.myZones, 'sMyZones', 'sZoneA');
  const seg = (sel, attr, cur) => document.querySelectorAll(sel).forEach(b => {
    const on = (b.dataset[attr] || '') === (cur || '');
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', String(on));
  });
  seg('#sDealFilter [data-sdeal]', 'sdeal', f.deal);
  seg('#sPlace [data-splace]', 'splace', salePlace);
  // No rents, metro or zones by the sea; areas only when there are a few.
  document.getElementById('saleFilterBar')?.classList.toggle('is-sea', atSea());
  document.getElementById('saleFilterBar')?.classList.toggle('one-area', atSea() && _SALE_AREA_ITEMS.length < 3);
  for (const o of document.querySelectorAll('#sSortSelect option[value="yield"]')) o.hidden = o.disabled = atSea();
  seg('#sSourceFilter [data-ssource]', 'ssource', f.source);
  if (_saleAreaMsd) _saleAreaMsd.setSelected(f.areas);
  const nMore = _saleChips(f).filter(c => ['condition', 'listed', 'source', 'minFloor', 'maxMetro', 'minEnergy', 'minScore', 'idQuery'].includes(c.key)).length;
  const badge = document.getElementById('sMoreBadge');
  if (badge) { badge.textContent = nMore || ''; badge.hidden = !nMore; }
  document.getElementById('sMoreBtn')?.classList.toggle('on', nMore > 0);
  const nMust = f.must.length;
  const mBadge = document.getElementById('sMustBadge');
  if (mBadge) { mBadge.textContent = nMust || ''; mBadge.hidden = !nMust; }
  document.getElementById('sMustBtn')?.classList.toggle('on', nMust > 0);
  // Tiles with "N · +M not known yet" over what the other filters keep.
  const grid = document.getElementById('sMustGrid');
  if (grid) {
    const base = saleRows().filter(l => _saleMatches(l, { ...f, must: [] }));
    renderMustGrid(grid, mustCounts(base, _saleMusts()), new Set(f.must), _saleMusts());
  }
}

function _saleChips(f) {
  const c = [], add = (key, label) => c.push({ key, label });
  if (f.myZones)   add('myZones', t(f.myZones === 'a' ? 'mz.chip_a' : 'mz.chip_ab'));
  if (f.areas.length) add('areas', f.areas.length > 2 ? `${f.areas.slice(0, 2).join(', ')} +${f.areas.length - 2}` : f.areas.join(', '));
  if (f.maxPrice)  add('maxPrice', t('chip.max_rent', { n: fmt(f.maxPrice) }));
  if (f.minRooms)  add('minRooms', t('chip.min_rooms', { n: f.minRooms }));
  if (f.minSqm)    add('minSqm', t('chip.min_sqm', { n: f.minSqm }));
  if (f.deal)      add('deal', t(f.deal === 'below' ? 'sale.deal_below' : 'sale.deal_yield'));
  if (f.condition) add('condition', t('cond.' + f.condition));
  if (f.listed)    add('listed', f.listed === 'today' ? t('chip.listed_today') : t('chip.listed_days', { n: f.listed }));
  if (f.minFloor !== '') add('minFloor', t('chip.min_floor', { n: f.minFloor }));
  if (f.maxMetro)  add('maxMetro', t('chip.max_metro', { n: fmt(Number(f.maxMetro)) }));
  if (f.minEnergy) add('minEnergy', t('chip.min_energy', { v: f.minEnergy }));
  if (f.minPhoto)  add('minPhoto', t('chip.min_photo', { n: f.minPhoto }));
  if (f.source)    add('source', siteName(f.source));
  for (const k of f.must) add('must:' + k, t('must.' + k));
  if (f.includeUnknown) add('includeUnknown', t('chip.include_unknown'));
  if (f.minScore)  add('minScore', t('chip.min_score', { n: f.minScore }));
  if (_saleIdQuery) add('idQuery', 'ID ' + _saleIdQuery);
  return c;
}

function _renderSaleChips(f, shown) {
  const box = document.getElementById('sActiveChips');
  if (!box) return;
  const chips = _saleChips(f), esc = escapeHtml;
  box.innerHTML = chips.map(c =>
    `<button type="button" class="fchip" data-sclear="${esc(c.key)}" aria-label="${esc(t('chip.remove') + ': ' + c.label)}">${esc(c.label)}${icon('x')}</button>`).join('')
    + (chips.length ? `<button type="button" class="btn btn-ghost btn-sm" data-sclear="all">${esc(t('filter.clear_filters'))}</button>` : '')
    + `<span class="fchips-count"><strong>${fmt(shown)}</strong> ${esc(t(shown === 1 ? 'sale.flat' : 'sale.flats'))}</span>`
    + (atSea() ? '' : `<button type="button" class="btn btn-ghost btn-sm" data-ss-menu="sale">${icon('bookmark')}<span>${escapeHtml(t('ss.button'))}${(n => n ? ' · ' + n : '')(savedSearches('sale').length)}</span></button>`);
}

function _clearSaleFilter(key) {
  if (key.startsWith('must:')) { _toggleSaleMust(key.slice(5)); return; }
  if (key === 'idQuery' || key === 'all') {
    _saleIdQuery = '';
    const idEl = document.getElementById('sIdSearch'); if (idEl) idEl.value = '';
    if (key === 'idQuery') { renderSales(); return; }
  }
  if (key === 'all') {
    const f = saleFilters();   // the mortgage inputs and the sort are settings, not filters
    _storeSaleFilters(Object.assign({}, SALE_DEFAULTS, { sort: f.sort, down: f.down, rate: f.rate, years: f.years }));
    _saleAreaMsd?.clear();
    renderSales();
    return;
  }
  _setSaleFilters({ [key]: Array.isArray(SALE_DEFAULTS[key]) ? [] : SALE_DEFAULTS[key] });
}

function _saleMatches(l, f) {
  const sc = window.sharedCollection;                 // a sale collection's link
  // The morning email's flats: all of them, whatever the filter bar says, by
  // id or duplicate group (as rentals.js applyRentFilters).
  if (sc?.kind === 'sale' && sc.email) return sc._ids.has(String(l.id)) || (!!l.dup_group && sc._ids.has(String(l.dup_group)));
  if (sc?.kind === 'sale' && !sc._ids.has(String(l.id))) return false;
  if (_saleIdQuery) return idMatches(l, _saleIdQuery);   // one flat: the other filters don't apply
  if (f.myZones && !inZoneScope(l, f.myZones)) return false;
  if (f.areas.length) {
    // Both sites' names: "porta romana" ⊂ "porta romana - medaglie d'oro".
    const nb = (l.neighbourhood || '').toLowerCase();
    if (!nb || !f.areas.some(a => { const al = a.toLowerCase(); return nb.includes(al) || al.includes(nb); })) return false;
  }
  if (f.maxPrice && l.price > f.maxPrice) return false;
  if (f.minRooms && (l.rooms ?? 0) < f.minRooms) return false;
  if (f.minSqm && (l.sqm ?? 0) < f.minSqm) return false;
  if (f.deal === 'below' && !(l.comps_sale_delta_pct != null && l.comps_sale_delta_pct <= -10)) return false;
  if (f.deal === 'yield' && !((l.estimated_yield_pct ?? 0) >= 5)) return false;
  if (f.condition) {
    const g = conditionGroup(l.condition);
    if (f.condition === 'premium' ? g !== 'premium' : g === 'needs_work') return false;
  }
  if (f.listed === 'today') {
    if (l.first_seen_date !== _localDateStr(new Date())) return false;
  } else if (f.listed) {
    const d = new Date(); d.setDate(d.getDate() - Number(f.listed));
    if (!l.first_seen_date || l.first_seen_date < d.toISOString().slice(0, 10)) return false;
  }
  if (f.minScore && (l.score_total ?? 0) < f.minScore) return false;
  const has = k => { const v = RENT_MUST_BY_KEY[k]?.value(l); return v === true || (v == null && f.includeUnknown); };
  // A flat is a real home or one to redo, never both: picking both means either.
  const homes = f.must.filter(k => k.startsWith('casa_'));
  if (homes.length && !homes.some(has)) return false;
  if (!f.must.every(k => k.startsWith('casa_') || has(k))) return false;
  if (f.source && (l.source || 'sale') !== f.source) return false;
  // As Rentals: an unknown floor or metro distance doesn't pass; an unknown
  // energy class does (partial data).
  if (f.minFloor !== '' && floorForFilter(l) < Number(f.minFloor)) return false;
  if (f.maxMetro && (l.metro_nearest_dist_m == null || l.metro_nearest_dist_m > Number(f.maxMetro))) return false;
  if (f.minEnergy && l.energy_class && (ENERGY_RANK[l.energy_class] || 0) < (ENERGY_MIN_RANK[f.minEnergy] || 0)) return false;
  if (f.minPhoto && !(l.photo_grade != null && l.photo_grade >= Number(f.minPhoto))) return false;   // not graded yet: out
  return true;
}

function _saleSorted(rows, f) {
  const key = {
    score: l => -(l.score_total ?? 0),
    price: l => l.price ?? Infinity,
    psqm: l => (l.ask_psqm ?? (l.sqm ? l.price / l.sqm : Infinity)),
    yield: l => -(l.estimated_yield_pct ?? -Infinity),
    delta: l => l.comps_sale_delta_pct ?? Infinity,
    newest: l => -new Date(l.first_seen_date || 0).getTime(),
    photo: l => -(l.photo_grade ?? -1),
  }[f.sort] || (l => -(l.score_total ?? 0));
  return rows.slice().sort((a, b) => key(a) - key(b));
}

function renderSales() {
  const grid = document.getElementById('saleGrid');
  if (!grid) return;
  _initSaleBar();
  const f = saleFilters();
  _syncSaleBar(f);
  const esc = escapeHtml;
  const all = saleRows();
  if (_saleLoads[salePlace] && !all.length) {
    _renderSaleChips(f, 0);
    grid.innerHTML = `<div class="empty-state">${esc(t('sale.loading'))}</div>`;
    return;
  }
  const rows = _saleSorted(all.filter(l => _saleMatches(l, f)), f);
  _renderSaleChips(f, rows.length);
  if (window.sharedCollection?.kind === 'sale') renderSharedCollectionBanner(rows.length, window.sharedCollection.listing_ids.length);
  if (activeTab === 'map' && _mapDataType === 'sales') _mapRender();
  if (!rows.length) {
    grid.innerHTML = `<div class="empty-state">${esc(t(all.length ? 'sale.none' : atSea() ? 'sea.empty' : 'sale.empty'))}
      ${all.length && _saleChips(f).length ? `<button type="button" class="btn btn-secondary btn-sm" data-sclear-grid>${esc(t('filter.clear_filters'))}</button>` : ''}</div>`;
    grid.querySelector('[data-sclear-grid]')?.addEventListener('click', () => _clearSaleFilter('all'));
    return;
  }
  grid.innerHTML = '';
  _saleRows = rows;
  _saleShown = 0;
  _saleAppendBatch(f);
}

// Infinite scroll, as Rentals: 60 cards, then 60 more as the end nears.
let _saleRows = [], _saleShown = 0, _saleObserver = null;
function _saleAppendBatch(f = saleFilters()) {
  const grid = document.getElementById('saleGrid');
  if (!grid) return;
  const batch = _saleRows.slice(_saleShown, _saleShown + 60);
  document.getElementById('saleSentinel')?.remove();
  if (!batch.length) return;
  grid.insertAdjacentHTML('beforeend', batch.map(l => saleCardHtml(l, f)).join(''));
  _saleShown += batch.length;
  if (typeof _observeScoreRings === 'function') _observeScoreRings(grid, false);   // final state, no count-up
  if (_saleObserver) { _saleObserver.disconnect(); _saleObserver = null; }
  const status = document.getElementById('saleScrollStatus');
  if (status) status.textContent = _saleShown < _saleRows.length
    ? t('scroll.of', { a: fmt(_saleShown), b: fmt(_saleRows.length) }) : '';
  if (_saleShown >= _saleRows.length) return;
  const s = document.createElement('div');
  s.id = 'saleSentinel';
  s.style.cssText = 'height:1px;pointer-events:none;grid-column:1/-1';
  grid.appendChild(s);
  _saleObserver = new IntersectionObserver(entries => { if (entries[0].isIntersecting) _saleAppendBatch(); },
                                           { rootMargin: '0px 0px 1200px 0px', threshold: 0 });
  _saleObserver.observe(s);
}

// ── Card ─────────────────────────────────────────────────────────────────────
// What the price was set against: similar flats, or the official range alone.
const saleDeltaTip = l => l.comps_sale_n ? t('sale.delta_tip', { n: l.comps_sale_n }) : t('sale.omi_tip');
// The street without the town's name: "Via Garibaldi".
function _saleStreet(l) {
  return l.address ? formatAddress(String(l.address).replace(isSea(l) ? /,?\s*la maddalena\b.*$/i : /,?\s*milano\s*$/i, '')) : '';
}
// By the sea nearly every listing's area is the town itself: the street leads.
function _saleZone(l) {
  return isSea(l) && /^la maddalena$/i.test((l.neighbourhood || '').trim()) ? '' : l.neighbourhood;
}
function _saleTitle(l) {
  if (isSea(l)) return formatAddress(_saleZone(l)) || _saleStreet(l) || (l.title || '').trim() || '–';
  return formatAddress(l.neighbourhood) || (l.address ? formatAddress(l.address) : '') || (l.title || '').trim() || '–';
}

function _saleDeltaHtml(l) {
  const dp = l.comps_sale_delta_pct;
  if (dp == null) return '';
  const tone = dp <= -5 ? 'good' : dp >= 5 ? 'bad' : 'at';
  return `<span class="deal-delta tone-${tone}" title="${escapeHtml(saleDeltaTip(l))}">${escapeHtml(Math.abs(dp) < 1 ? t('card.in_line') : t('sale.vs_nearby', { pct: fmtPct(dp) }))}</span>`;
}

function _saleSeenMeta(l) {
  // Everything was first seen on the first sweep: no "new today" for those.
  if (!l.first_seen_date || l.first_seen_date <= _saleSince(l)) return '';
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const d = new Date(l.first_seen_date); d.setHours(0, 0, 0, 0);
  const days = Math.round((today - d) / 86400000);
  return `<span title="${escapeHtml(fmtDate(l.first_seen_date))}">${icon('clock')}${escapeHtml(days <= 0 ? t('card.seen_today') : t('card.seen_days', { n: fmt(days) }))}</span>`;
}

// What owning costs a month next to renting it, in one line. Condo fees
// unknown (64 % of sales) are shown as unknown, not taken as €0 — the old
// "Owning: €X/mo with fees" claimed fees it didn't have.
// How the comparable rent was set to this flat's quality (sales_scan.
// rent_quality, in estimated_rent_method: "rentals_700m;q=+9;photos").
function _rentQuality(l) {
  const m = /;q=([+-]?\d+);(photos|stated)/.exec(l.estimated_rent_method || '');
  return m ? { pct: +m[1], photos: m[2] === 'photos' } : null;
}

// "€280 more than renting one of the same quality" — or "a similar one" when
// its photos weren't read and only the stated condition was matched.
function _ownGapText(l, gap) {
  const as = t(_rentQuality(l)?.photos ? 'own.as_quality' : 'own.as_similar');
  return Math.abs(gap) < 50 ? t('own.same', { as }) : t(gap > 0 ? 'own.more' : 'own.less', { v: fmt(_round10(Math.abs(gap))), as });
}

function _ownLineHtml(l, f) {
  const pay = mortgagePayment(l.price, f);
  if (!pay) return '';
  const esc = escapeHtml;
  const condo = Number(l.spese_condominiali || l.condominium_fees) || 0;
  const known = condo > 0 || l.condo_included === true;
  const own = _round10(pay + condo);
  const rent = l.estimated_rent_mo;
  let html = `<b>€${fmt(own)}</b>${known ? '' : ' + ' + _unkHtml(t('own.condo'))} ${esc(t('own.to_own'))}`;
  if (rent && known) {
    const gap = own - rent;
    html += '<i aria-hidden="true">·</i>' + `<span class="${Math.abs(gap) < 50 ? '' : gap > 0 ? 'tone-warn' : 'tone-good'}">${esc(_ownGapText(l, gap))}</span>`;
  } else if (rent) {
    html += `<i aria-hidden="true">·</i><span title="${esc(t('sale.rent_tip', { n: l.estimated_rent_n_comps || 0 }))}">${esc(t('own.rent', { v: fmt(_round10(rent)) }))}</span>`;
  }
  return `<div class="card-own" title="${esc(t('sale.pay_tip', { down: fmt(Math.round(saleDown(l.price, f) / l.price * 100)), rate: fmt1(f.rate), years: fmt(f.years) }))}">${html}</div>`;
}

// Freshness on a sale card: online for over six months in amber (27 % of
// dated sales), else "seen N days ago" — but not for the first sweep's rows.
const LONG_ONLINE_SALE_DAYS = 180;
function _saleFreshHtml(l) {
  const d = daysOnline(l);
  if (d != null && d > LONG_ONLINE_SALE_DAYS) return _freshFootHtml(l, LONG_ONLINE_SALE_DAYS);
  if (!l.first_seen_date || l.first_seen_date <= _saleSince(l)) return '';
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const day = new Date(l.first_seen_date); day.setHours(0, 0, 0, 0);
  const days = Math.round((today - day) / 86400000);
  return `<span class="foot-fresh" title="${escapeHtml(fmtDate(l.first_seen_date))}">${escapeHtml(days <= 0 ? t('card.seen_today') : t('card.seen_days', { n: fmt(days) }))}</span>`;
}

// opts.fit: For you shows its fit in the ring instead of the score.
function saleCardHtml(l, f, opts = {}) {
  const esc = escapeHtml;
  const psqm = l.ask_psqm || (l.sqm ? Math.round(l.price / l.sqm) : null);
  const isNew = l.first_seen_date && l.first_seen_date > _saleSince(l)
    && (Date.now() - new Date(l.first_seen_date)) / 86400000 <= 3;
  const site = siteName(l.source);
  const id = esc(String(l.id));
  const title = _saleTitle(l);
  const street = _saleStreet(l);
  const others = alsoOnSites(l) ? alsoOnSites(l).split(', ').length : 0;
  const openLabel = (site === 'Casa.it' ? site : site.replace('.it', '')) + (others ? ` +${others}` : '');
  const topRight = _priceCutBadge(l) || (isNew ? `<span class="card-photo-new-badge">${esc(t('badge.new'))}</span>` : '');
  const vs = _vsNearbyHtml(l.comps_sale_delta_pct, saleDeltaTip(l));
  return `<article class="card sale-card" data-listing-id="${id}" data-card-open="sale">
    ${l.thumbnail ? `<div class="card-photo" data-photo-id="${id}"><div class="card-photo-wrap" data-open-sale="${id}" aria-label="${esc(t('card.details') + ': ' + title)}"><div class="card-photo-track"><img class="card-thumb" src="${_safeUrl(l.thumbnail)}" alt="" loading="lazy" draggable="false"></div>${topRight}</div>${(l.photo_count || 0) !== 1 ? `
       <button type="button" class="card-photo-nav prev" data-photo-step="-1" aria-label="${esc(t('pv.prev'))}" tabindex="-1">${icon('chevron-left')}</button>
       <button type="button" class="card-photo-nav next" data-photo-step="1" aria-label="${esc(t('pv.next'))}" tabindex="-1">${icon('chevron-right')}</button>
       <span class="card-photo-count" hidden></span>` : ''}</div>` : ''}
    <div class="card-body">
      <div class="card-top">
        <div class="card-top-main">
          <div class="card-price"><span class="price-main">€${fmt(l.price)}</span></div>
          ${psqm ? `<div class="card-money"><span>€${fmt(Math.round(psqm))}/m²</span>${vs ? '<i aria-hidden="true">·</i>' + vs : ''}</div>` : ''}
        </div>
        ${opts.fit != null ? scoreRingHtml(l, 40, { value: opts.fit, caption: t('ring.fit') }) : scoreRingHtml(l, 40, { caption: t('ring.score') })}
      </div>
      ${_factsHtml(l)}
      ${_placeHtml(title, street, `data-open-sale="${id}"`)}
      ${_placeSubHtml(l)}
      ${_ownLineHtml(l, f)}
    </div>
    ${_cardFootHtml({
      metaHtml: (typeof _metroFootHtml === 'function' ? _metroFootHtml(l) : '') + _saleFreshHtml(l),
      favHtml: (() => { const fav = isSaleFav(l.id); return `<button type="button" class="btn btn-secondary btn-icon btn-fav${fav ? ' is-fav' : ''}" data-sale-id="${id}"
              aria-pressed="${fav}" aria-label="${esc(t(fav ? 'card.unsave' : 'card.save'))}" title="${esc(t(fav ? 'card.unsave' : 'card.save'))}">${favBtnInner()}</button>`; })(),
      openHtml: `<a class="btn btn-secondary btn-open" href="${_safeUrl(l.url)}" target="_blank" rel="noopener"
         title="${esc(t('lm.open_on', { site }) + (others ? ' · ' + t('card.also_on', { sites: alsoOnSites(l) }) : ''))}">${esc(openLabel)}${icon('external-link')}</a>`,
    })}
  </article>`;
}

// ── Details (the rentals' #listingModal, with sale content) ─────────────────
function openSaleModal(id) {
  const l = allSaleRows().find(x => String(x.id) === String(id));
  const box = document.getElementById('listingModal');
  if (!l || !box) return;
  _lmListing = l;
  if (box.hidden) _lmLastFocus = document.activeElement;
  document.getElementById('lmBody').innerHTML = saleModalHtml(l);
  box.hidden = false;
  document.body.classList.add('lm-open');
  box.querySelector('.lm-close')?.focus();
  box.classList.remove('is-past-sum');
  _lmLoadPhotos(l);
  lmLoadMapSnip(l);
  _lmAfterRender(l, 'sale');
}

document.addEventListener('click', e => {
  const o = e.target.closest && e.target.closest('[data-open-sale]');
  if (o) { e.preventDefault(); openSaleModal(o.dataset.openSale); return; }
  // "Change down payment, rate, years" in Details → the bar's More filters.
  if (e.target.closest && e.target.closest('[data-sale-mortgage]')) {
    document.querySelector('#listingModal .lm-close')?.click();
    _toggleSalePanel('more');
    document.getElementById('sDown')?.focus();
  }
});



function saleModalHtml(l) {
  return lmSheetHtml(l, 'sale');
}

// Owning vs renting: one table in the rentals' cost-table style — payment
// (with its terms), condo fees, the monthly total, renting a similar flat,
// and the gap; the yield as one quiet line under it.
function _saleOwnTableHtml(l, f) {
  if (isSea(l)) return _seaCostTableHtml(l, f);
  const esc = escapeHtml;
  const pay = _round10(mortgagePayment(l.price, f));
  if (!pay) return '';
  const down = saleDown(l.price, f);
  const condo = Number(l.spese_condominiali || l.condominium_fees) || 0;
  const known = condo > 0 || l.condo_included === true;
  const heat = Number(l.heating_mo) || 0;
  const own = _round10(pay + condo + heat);
  const rent = l.estimated_rent_mo;
  const row = (k, v, cls = '') => `<tr class="${cls}"><td>${k}</td><td>${v}</td></tr>`;
  let rows = row(esc(t('sale.t_payment')), `€${fmt(pay)}`);
  rows += `<tr class="is-sub"><td colspan="2">${esc(t('sale.t_payment_sub', { down: fmt(Math.round(down)), p: fmt(Math.round(down / l.price * 100)), rate: fmt1(f.rate), years: fmt(f.years) }))} · <button type="button" class="btn-link" data-sale-mortgage>${esc(t('sale.change'))}</button></td></tr>`;
  rows += row(esc(t('sale.condo_row')), known ? `€${fmt(condo)}` : `<span class="lm-muted">${esc(t('cost.not_stated'))}</span>`, known ? '' : 'is-muted');
  if (heat) rows += row(esc(t('cost.heating')), `€${fmt(heat)}`);
  rows += row(esc(t('sale.to_own_row')), known ? `€${fmt(own)}` : `€${fmt(own)} + ${_unkHtml(t('own.condo'))}`, 'is-total');
  rows += row(esc(t('sale.rent_similar')), rent ? `~€${fmt(_round10(rent))}` : `<span class="lm-muted">${esc(t('sale.no_rent'))}</span>`);
  if (rent) rows += `<tr class="is-sub"><td colspan="2">${esc(t('sale.t_rent_sub', { n: fmt(l.estimated_rent_n_comps || 0) }))}</td></tr>`;
  const q = rent && _rentQuality(l);
  if (q) rows += `<tr class="is-sub"><td colspan="2">${esc(t(q.photos ? 'sale.t_quality' : 'sale.t_quality_stated', {
    pct: `${q.pct > 0 ? '+' : q.pct < 0 ? '−' : ''}${Math.abs(q.pct)}`, g: l.photo_grade != null ? fmtNum(l.photo_grade, l.photo_grade % 1 ? 1 : 0) : '' }))}</td></tr>`;
  if (rent) {
    const gap = own - rent;
    const txt = !known ? `<span class="lm-muted">${esc(t('sale.no_compare_condo'))}</span>`
      : Math.abs(gap) < 50 ? esc(_ownGapText(l, gap))
      : `<span class="tone-${gap > 0 ? 'warn' : 'good'}">${esc(_ownGapText(l, gap))}</span>`;
    rows += `<tr class="is-gap"><td colspan="2">${txt}</td></tr>`;
  }
  const y = l.estimated_yield_pct;
  const yieldLine = y ? `<div class="lm-yield">${esc(t('sale.yield_line', { g: fmt1(y) }))}${known && rent ? esc(t('sale.yield_net', { n: fmt1((rent - condo) * 12 / l.price * 100) })) : ''}</div>` : '';
  return `<section class="lm-sec" id="lmOwn"><h3 class="lm-sec-title">${esc(t('sale.own_vs_rent'))}</h3>
    <table class="lm-costs lm-own">${rows}</table>${yieldLine}<div class="lm-fine">${esc(t('sale.estimate_note'))}</div></section>`;
}

// La Maddalena: what buying it costs, as a second home — no renting it out to
// set it against. The two taxes run on the cadastral value, which no listing
// states: given per €100 of rendita, with the rendita to ask for.
//   registration tax, from a private seller: rendita × 1.05 × 120 × 9 % (at least €1,000)
//   IMU a year: rendita × 1.05 × 160 × the town's rate, 1.06 % at the ordinary most
const SEA_REG_PER_100 = 100 * 1.05 * 120 * 0.09;      // 1,134
const SEA_IMU_PER_100 = 100 * 1.05 * 160 * 0.0106;    // 178
function _seaCostTableHtml(l, f) {
  const esc = escapeHtml, pay = _round10(mortgagePayment(l.price, f)), down = saleDown(l.price, f);
  const condo = Number(l.spese_condominiali || l.condominium_fees) || 0;
  const known = condo > 0 || l.condo_included === true;
  const row = (k, v, cls = '') => `<tr class="${cls}"><td>${k}</td><td>${v}</td></tr>`;
  const sub = s => `<tr class="is-sub"><td colspan="2">${s}</td></tr>`;
  let rows = '';
  if (pay) {
    rows += row(esc(t('sale.t_payment')), `€${fmt(pay)}`);
    rows += sub(`${esc(t('sale.t_payment_sub', { down: fmt(Math.round(down)), p: fmt(Math.round(down / l.price * 100)), rate: fmt1(f.rate), years: fmt(f.years) }))} · <button type="button" class="btn-link" data-sale-mortgage>${esc(t('sale.change'))}</button>`);
  }
  rows += row(esc(t('sale.condo_row')), known ? `€${fmt(condo)}` : `<span class="lm-muted">${esc(t('cost.not_stated'))}</span>`, known ? '' : 'is-muted');
  if (pay) rows += row(esc(t('sale.to_own_row')), known ? `€${fmt(_round10(pay + condo))}` : `€${fmt(pay)} + ${_unkHtml(t('own.condo'))}`, 'is-total');
  rows += row(esc(t('sea.reg_tax')), esc(t('sea.per_100', { v: fmt(Math.round(SEA_REG_PER_100)) })));
  rows += sub(esc(t('sea.reg_tax_sub')));
  rows += row(esc(t('sea.imu')), esc(t('sea.per_100', { v: fmt(Math.round(SEA_IMU_PER_100)) })));
  rows += sub(esc(t('sea.imu_sub')));
  return `<section class="lm-sec" id="lmOwn"><h3 class="lm-sec-title">${esc(t('sea.costs'))}</h3>
    <table class="lm-costs lm-own">${rows}</table><div class="lm-fine">${esc(t('sea.costs_note'))}</div></section>`;
}

// ── Tools → Areas for sale ───────────────────────────────────────────────────
// Which macro-areas the scanners read for sale and the price / rooms limits
// (api.py /api/sale-areas → sales_scan.set_sale_areas; both daemons sweep
// the new set at their next pause). Local dashboard only.
let _saleCfg = null;

async function loadSaleAreasCard() {
  const card = document.getElementById('saleAreasCard');
  if (!card) return;
  card.hidden = !(typeof IS_LIVE !== 'undefined' && IS_LIVE);
  if (card.hidden) return;
  try { _saleCfg = await fetch('/api/sale-areas').then(r => r.json()); } catch { _saleCfg = null; }
  if (!_saleCfg) return;
  document.getElementById('saleCfgPrice').value = _saleCfg.max_price || '';
  document.getElementById('saleCfgRooms').value = _saleCfg.min_rooms || '';
  _renderSaleAreasGrid();
  if (card.dataset.wired) return;
  card.dataset.wired = '1';
  document.getElementById('saleAreasGrid').addEventListener('click', e => {
    const c = e.target.closest('.scan-area-card');
    if (!c) return;
    e.preventDefault();
    const sel = new Set(_saleCfg.selected || []);
    sel.has(c.dataset.slug) ? sel.delete(c.dataset.slug) : sel.add(c.dataset.slug);
    _saleCfg.selected = [...sel];
    _renderSaleAreasGrid();
  });
  document.getElementById('btnSaleAreasAll').addEventListener('click', () => {
    _saleCfg.selected = _saleCfg.areas.map(a => a.slug); _renderSaleAreasGrid();
  });
  document.getElementById('btnSaleAreasNone').addEventListener('click', () => {
    _saleCfg.selected = []; _renderSaleAreasGrid();
  });
  document.getElementById('btnSaleAreasSave').addEventListener('click', async () => {
    const status = document.getElementById('saleAreasStatus');
    try {
      _saleCfg = await fetch('/api/sale-areas', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ immobiliare: _saleCfg.selected,
                               max_price: Number(document.getElementById('saleCfgPrice').value) || null,
                               min_rooms: Number(document.getElementById('saleCfgRooms').value) || null }),
      }).then(r => r.json());
      status.textContent = t('sale.scan_saved');
      _renderSaleAreasGrid();
    } catch {
      status.textContent = t('sale.scan_error');
    }
  });
}

function _renderSaleAreasGrid() {
  const grid = document.getElementById('saleAreasGrid');
  if (!grid || !_saleCfg) return;
  const sel = new Set(_saleCfg.selected || []);
  grid.innerHTML = (_saleCfg.areas || []).map(a => {
    const on = sel.has(a.slug);
    return `<label class="scan-area-card${on ? ' scan-area-card-on' : ''}" data-slug="${escapeHtml(a.slug)}">
        <input type="checkbox"${on ? ' checked' : ''}>
        <div class="scan-area-card-content"><div class="scan-area-name">${escapeHtml(a.name)}</div></div>
        <div class="scan-area-toggle"><div class="toggle-track${on ? ' toggle-on' : ''}"><div class="toggle-thumb"></div></div></div>
      </label>`;
  }).join('');
  const count = document.getElementById('saleAreasCount');
  if (count) count.textContent = t('sale.areas_count', { n: sel.size, total: (_saleCfg.areas || []).length });
}
