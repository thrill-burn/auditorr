// Prune's page rules (PRUNE P8, prompts/active/PRUNE.md §4). No React, so
// `backend_tests/test_prune_rules.py` runs them under node.
//
// The server sends facts (each unit's bytes, Plex plays, each group's torrents
// and their upload in each window) and never a score: the page classifies and
// ranks here, so a weight moved re-ranks at once. Execute (phase 3) never reads
// a score; it re-verifies the facts.
//
// **Protections first, weights second.** A group is a candidate only when every
// unit in it is, and nothing gates it. "Couldn't ask" is never "never watched"
// (P1): a unit Plex doesn't place is Unknown, and so is its group.

export const FINISHED_PCT = 85            // Tautulli's default "watched" percent, the default
export const WINDOWS = [7, 30, 90, 180, 365]
export const PREFS_KEY = 'auditorr_prune_prefs'
export const PREFS_VERSION = 1
const MONTH = 30.44
// A title that uploads a quarter of its size a month is fully earning its keep.
export const YIELD_FULL_PER_MONTH = 0.25

export const PRESETS = {
  watched: { label: 'Watched & done', weights: { size: 1, watch: 3, yield: 1, age: 1 } },
  seed:    { label: 'Seed-first',     weights: { size: 1, watch: 1, yield: 3, age: 0 } },
  space:   { label: 'Space saver',    weights: { size: 3, watch: 1, yield: 1, age: 1 } },
}
export const WEIGHT_KEYS = ['size', 'watch', 'yield', 'age']

// Each threshold: [default, min, max].
export const THRESHOLDS = {
  finishedPct:     [FINISHED_PCT, 50, 100],
  newDays:         [60, 0, 3650],
  recentDays:      [30, 1, 365],
  doneMonths:      [6, 0, 120],
  abandonedMonths: [3, 0, 120],
  regularGapDays:  [30, 1, 365],
  regularMonths:   [6, 1, 120],
  lastSeeders:     [2, 0, 50],
}

// Every watch class (§4), in the order `classifyUnit` tries them: a movie or
// season takes the first that fits. `level` is its prune priority unless the
// user picks another (P16): `never` keeps it protected, and `low`, `normal`
// and `high` make it a candidate, ranked sooner the higher. `fixed` classes
// take none: Unknown is never a candidate ("couldn't ask" is never "never
// watched", P1), and Kept is the user's own keep label or tag.
export const CLASSES = {
  unknown:    { label: 'Unknown',          fixed: 'unknown' },
  kept:       { label: 'Kept',             fixed: 'protected' },
  regular:    { label: 'Regular',          level: 'never' },
  seasonal:   { label: 'Seasonal',         level: 'never' },
  upnext:     { label: 'Up next',          level: 'never' },
  new:        { label: 'New',              level: 'never' },
  shelf:      { label: 'Shelf',            level: 'normal' },
  recent:     { label: 'Watched recently', level: 'never' },
  done:       { label: 'Done',             level: 'normal' },
  inprogress: { label: 'In progress',      level: 'never' },
  abandoned:  { label: 'Abandoned',        level: 'high' },
}
export const LEVELS = ['never', 'low', 'normal', 'high']
export const CLASS_KEYS = Object.keys(CLASSES).filter(k => !CLASSES[k].fixed)
// A candidate's watch history says keep it this much (0–1), at most: High is
// the band 0–0.3, Normal 0.3–0.6, Low 0.6–0.9, so the priority decides first.
// Within the band it falls with how long nobody's played it (or, never played,
// how long it's been in the library), over `STALE_DAYS`.
const LEVEL_TOP = { low: 0.9, normal: 0.6, high: 0.3 }
const LEVEL_BAND = 0.3
export const STALE_DAYS = 730

export const DEFAULT_PREFS = {
  version: PREFS_VERSION,
  preset: 'watched',
  weights: { ...PRESETS.watched.weights },
  window: 90,
  ...Object.fromEntries(Object.entries(THRESHOLDS).map(([k, [d]]) => [k, d])),
  classes: Object.fromEntries(CLASS_KEYS.map(k => [k, CLASSES[k].level])),
}

// A class's prune priority under `prefs`, or its fixed pile.
export function levelOf(prefs, cls) {
  const c = CLASSES[cls]
  if (!c) return 'never'
  if (c.fixed) return c.fixed === 'unknown' ? 'unknown' : 'never'
  const v = prefs?.classes?.[cls]
  return LEVELS.includes(v) ? v : c.level
}

// The pile a unit's class puts it in: 'unknown', 'protected' or 'candidate'.
export function pileOf(prefs, cls) {
  const l = levelOf(prefs, cls)
  return l === 'unknown' ? 'unknown' : l === 'never' ? 'protected' : 'candidate'
}

// What holds a group back when none of its titles is protected (`gate`).
export const GATES = {
  client:  'Client unknown',
  hnr:     'Seed time owed',
  seeders: 'Last seeders',
}

const MONTH_NAMES = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
  'August', 'September', 'October', 'November', 'December']

const clamp01 = x => Math.max(0, Math.min(1, x))
const isInt = v => typeof v === 'number' && Number.isFinite(v)
// The newest day of a list of plays; a loop, since spreading a long list into
// Math.max can overflow the stack.
function maxDay(plays) {
  let m = null
  for (const p of plays) if (m == null || p[0] > m) m = p[0]
  return m
}

// ── Prefs ────────────────────────────────────────────────────────────────────

// A stored value that doesn't fit falls back to its default, one key at a time.
export function normalizePrefs(raw) {
  const p = { ...DEFAULT_PREFS, weights: { ...DEFAULT_PREFS.weights }, classes: { ...DEFAULT_PREFS.classes } }
  if (!raw || typeof raw !== 'object' || raw.version !== PREFS_VERSION) return p
  if (raw.preset === 'custom' || PRESETS[raw.preset]) p.preset = raw.preset
  if (WINDOWS.includes(raw.window)) p.window = raw.window
  for (const [k, [, lo, hi]] of Object.entries(THRESHOLDS)) {
    if (isInt(raw[k]) && raw[k] >= lo && raw[k] <= hi) p[k] = Math.round(raw[k])
  }
  // Prefs stored before P16 have no classes: each takes its default.
  if (raw.classes && typeof raw.classes === 'object') {
    for (const k of CLASS_KEYS) {
      if (LEVELS.includes(raw.classes[k])) p.classes[k] = raw.classes[k]
    }
  }
  if (p.preset === 'custom' && raw.weights && typeof raw.weights === 'object') {
    for (const k of WEIGHT_KEYS) {
      const w = raw.weights[k]
      if (isInt(w) && w >= 0 && w <= 3) p.weights[k] = Math.round(w)
    }
  } else if (PRESETS[p.preset]) {
    p.weights = { ...PRESETS[p.preset].weights }
  }
  return p
}

export function readPrefs(storage) {
  try {
    const s = storage && storage.getItem(PREFS_KEY)
    return normalizePrefs(s ? JSON.parse(s) : null)
  } catch {
    return normalizePrefs(null)
  }
}

// Written only when the user changes something, never on load: a stored value
// is then evidence somebody chose it (Backfill's PREFS_VERSION lesson).
export function writePrefs(storage, prefs) {
  try {
    storage && storage.setItem(PREFS_KEY, JSON.stringify(prefs))
  } catch { /* private mode, quota: the page still works */ }
}

export function withPreset(prefs, preset) {
  if (preset === 'custom') return { ...prefs, preset }
  return { ...prefs, preset, weights: { ...PRESETS[preset].weights } }
}

export function withWeight(prefs, key, value) {
  return { ...prefs, preset: 'custom', weights: { ...prefs.weights, [key]: value } }
}

export function withClassLevel(prefs, cls, level) {
  if (!CLASS_KEYS.includes(cls) || !LEVELS.includes(level)) return prefs
  return { ...prefs, classes: { ...DEFAULT_PREFS.classes, ...prefs.classes, [cls]: level } }
}

// Whether the watch classes (their priorities and every threshold) are the
// defaults, and the prefs with them put back. Rank by, the window and the
// weights are left as they are.
export function classesAtDefaults(prefs) {
  return CLASS_KEYS.every(k => levelOf(prefs, k) === CLASSES[k].level)
    && Object.entries(THRESHOLDS).every(([k, [d]]) => prefs[k] === d)
}

export function withClassDefaults(prefs) {
  const p = { ...prefs, classes: { ...DEFAULT_PREFS.classes } }
  for (const [k, [d]] of Object.entries(THRESHOLDS)) p[k] = d
  return p
}

// ── The upload filter (P13) ──────────────────────────────────────────────────
//
// Whose upload counts, and whether to see only the titles with none (or some)
// there. Picked on the page, since it changes day to day (the user,
// 2026-12-14: it was a tick box per tracker in Settings). It's sessionStorage,
// like Triage's and Cleanup's filters (#28): this page leads to deletes, and a
// pick left from last week must not hide titles. `trackers` [] is every
// tracker; `show` is 'all', 'none' (no upload in the window) or 'some'.
export const FILTER_KEY = 'auditorr_prune_filter'
export const SHOW_UPLOAD = ['all', 'none', 'some']

export function normalizeFilter(raw) {
  const f = { trackers: [], show: 'all' }
  if (!raw || typeof raw !== 'object') return f
  if (Array.isArray(raw.trackers)) {
    f.trackers = [...new Set(raw.trackers.filter(t => typeof t === 'string' && t))]
  }
  if (SHOW_UPLOAD.includes(raw.show)) f.show = raw.show
  return f
}

export function readFilter(storage) {
  try {
    const s = storage && storage.getItem(FILTER_KEY)
    return normalizeFilter(s ? JSON.parse(s) : null)
  } catch {
    return normalizeFilter(null)
  }
}

export function writeFilter(storage, filter) {
  try {
    storage && storage.setItem(FILTER_KEY, JSON.stringify(filter))
  } catch { /* private mode, quota: the page still works */ }
}

// The picked trackers this answer still lists. A tracker gone since it was
// picked drops out, and none left is every tracker, never none.
export function pickedTrackers(data, filter) {
  const known = new Set(data?.trackers || [])
  return (filter?.trackers || []).filter(t => known.has(t))
}

// The groups the `show` choice keeps. "No upload" needs the figure known: a
// torrent the client couldn't be asked about hasn't uploaded nothing, it's
// unknown (P1), so it's in neither.
export function filterGroups(groups, filter) {
  if (filter?.show === 'none') return groups.filter(g => g.yieldKnown && g.yieldBytes === 0)
  if (filter?.show === 'some') return groups.filter(g => g.yieldBytes > 0)
  return groups
}

// The first day the upload history covers when it starts inside the window
// (the figures are "since" it), else null. Never when the server estimated
// the part before it (P14): then the window is the whole window.
export function uploadSince(data, windowDays) {
  if (data?.uploads?.estimated) return null
  const first = data?.uploads?.first_day ? isoDay(data.uploads.first_day) : null
  return first != null && first > data.today - windowDays ? first : null
}

// The day before which a window's figures are estimated (P14), when the
// window starts before it, else null. With no history yet it's today.
export function uploadEstimatedBefore(data, windowDays) {
  if (!data?.uploads?.estimated || data.today == null) return null
  const first = data.uploads.first_day ? isoDay(data.uploads.first_day) : data.today
  return first > data.today - windowDays ? first : null
}

// ── Dates ────────────────────────────────────────────────────────────────────

// An epoch day as [year, day of year 0–365, month 0–11], in UTC.
function ymd(day) {
  const d = new Date(day * 86400000)
  const y = d.getUTCFullYear()
  const start = Date.UTC(y, 0, 1) / 86400000
  return [y, Math.floor(day - start), d.getUTCMonth()]
}

// ── One unit ─────────────────────────────────────────────────────────────────

// How much of a unit is finished: `[n, of]`, episodes for a season (files
// standing in for episodes), and 1 of 1 or 0 of 1 for a movie.
function finishedOf(unit, completed) {
  if (unit.service !== 'sonarr') return [completed.length > 0 ? 1 : 0, 1]
  const eps = new Set(completed.filter(p => p[2] != null).map(p => p[2]))
  return [eps.size || completed.length, Math.max(1, unit.files || 1)]
}

// The same film or episode finished again a year or more later, within three
// weeks of the same time of year: a Christmas film. Returns the month it comes
// back in, or null. Plays of different things don't count, nor two plays a few
// days apart across New Year: a season watched once, slowly, isn't seasonal.
// It lapses once no play has come back for two years and the window
// (`SEASON_KEEP_DAYS`), so a film last watched three Christmases ago is judged
// by its plays like anything else.
//
// Each thing's days are sorted, and each play looks one, two, … years back by
// bisection: about n·years·log n, where comparing every pair was quadratic for
// a show watched all year.
const SEASON_DAYS = 21
const YEAR_DAYS = 365.25
export const SEASON_KEEP_DAYS = 2 * 365 + SEASON_DAYS
function anyIn(days, lo, hi, end) {
  let a = 0, b = end
  while (a < b) { const m = (a + b) >> 1; if (days[m] < lo) a = m + 1; else b = m }
  return a < end && days[a] <= hi
}
function seasonal(unit, completed, today) {
  const byThing = new Map()
  for (const p of completed) {
    // A season's play with no episode number can't say which episode came back.
    if (unit.service === 'sonarr' && p[2] == null) continue
    const k = p[2] ?? -1
    if (!byThing.has(k)) byThing.set(k, [])
    byThing.get(k).push(p[0])
  }
  let best = null
  for (const days of byThing.values()) {
    if (days.length < 2) continue
    days.sort((x, y) => x - y)
    for (let i = 1; i < days.length; i++) {
      const d = days[i]
      if (best != null && d <= best) continue
      for (let y = 1; ; y++) {
        const t = d - Math.round(y * YEAR_DAYS)
        if (t + SEASON_DAYS < days[0]) break
        if (anyIn(days, t - SEASON_DAYS, t + SEASON_DAYS, i)) { best = d; break }
      }
    }
  }
  if (best == null || today - best > SEASON_KEEP_DAYS) return null
  return MONTH_NAMES[ymd(best)[2]]
}

// How many days the completed plays span, first to last. Watched again weeks
// later, or watched all along (a show on every evening), spans weeks; one sitting
// spans a day or two.
function span(completed) {
  let lo = null, hi = null
  for (const p of completed) {
    if (lo == null || p[0] < lo) lo = p[0]
    if (hi == null || p[0] > hi) hi = p[0]
  }
  return lo == null ? 0 : hi - lo
}

// The share of a play that counts as finished, as a percentage.
const finishedPct = prefs => (isInt(prefs?.finishedPct) ? prefs.finishedPct : FINISHED_PCT)

// `{cls, last, note, finished, of, best, span}` for one unit. `ctx` is
// `{today, prefs, recentSeasons}`, `recentSeasons` a Map of series key →
// seasons with a play in the recent days. `finished`/`of` are the episodes
// finished (`finishedOf`), `best` the furthest any play got (a percentage) and
// `span` the days the finished plays spread over: what a row says about why
// it's in its class (P16).
export function classifyUnit(unit, ctx) {
  const { today, prefs } = ctx
  if (unit.in_plex !== true) return { cls: 'unknown', last: null, note: unit.in_plex === false ? 'not_in_plex' : 'plex_unavailable' }
  if (unit.kept) return { cls: 'kept', last: lastPlay(unit), note: unit.kept }
  const plays = unit.plays || []
  const pct = finishedPct(prefs)
  const completed = plays.filter(p => (p[1] ?? 0) >= pct)
  const last = maxDay(plays)
  const [done, of] = finishedOf(unit, completed)
  let best = null
  for (const p of plays) if (isInt(p[1]) && (best == null || p[1] > best)) best = p[1]
  const spanDays = span(completed)
  const out = (cls, note = null) => ({ cls, last, note, finished: done, of, best, span: spanDays })
  if (completed.length) {
    // Regular first: a show watched all year is also watched every December.
    const lastDone = maxDay(completed)
    if (spanDays >= prefs.regularGapDays && today - lastDone <= prefs.regularMonths * MONTH) {
      return out('regular')
    }
    const month = seasonal(unit, completed, today)
    if (month) return out('seasonal', month)
  }
  if (!plays.length) {
    if (unit.service === 'sonarr') {
      const seen = ctx.recentSeasons.get(seriesKey(unit)) || []
      if (seen.some(s => s < unit.season)) return out('upnext')
    }
    const added = addedDay(unit)
    if (added == null) return out('new', 'age_unknown')
    return out(today - added < prefs.newDays ? 'new' : 'shelf')
  }
  const since = today - last
  if (done >= of) {
    return out(since >= prefs.doneMonths * MONTH ? 'done' : 'recent')
  }
  return out(since >= prefs.abandonedMonths * MONTH ? 'abandoned' : 'inprogress')
}

function lastPlay(unit) {
  return maxDay(unit.plays || [])
}

export function seriesKey(unit) {
  return `${unit.connection_id}|${unit.arr_id}`
}

function addedDay(unit) {
  return isInt(unit.added) ? Math.floor(unit.added / 86400) : null
}

function recentSeasons(units, today, prefs) {
  const out = new Map()
  for (const u of units) {
    if (u.service !== 'sonarr' || !u.plays?.length) continue
    if (today - maxDay(u.plays) > prefs.recentDays) continue
    const k = seriesKey(u)
    if (!out.has(k)) out.set(k, [])
    out.get(k).push(u.season)
  }
  return out
}

// How long nobody's touched a unit, in days: since its last play, or never
// played, since it was added. Null when neither is known.
export function idleDays(unit, today) {
  const from = isInt(unit.c?.last) ? unit.c.last : addedDay(unit)
  return from == null ? null : Math.max(0, today - from)
}

// How much a unit's watch history says keep it, 0–1 (P16): its class's
// priority picks the band (`LEVEL_TOP`), and the longer nobody's touched it
// the lower in the band. An unknown idle time sits mid-band. A protected
// class says keep it outright, though a candidate group never holds one.
export function watchKeep(unit, today, prefs) {
  const top = LEVEL_TOP[levelOf(prefs, unit.c.cls)]
  if (top == null) return 1
  const idle = idleDays(unit, today)
  return top - LEVEL_BAND * (idle == null ? 0.5 : clamp01(idle / STALE_DAYS))
}

// ── Titles ───────────────────────────────────────────────────────────────────

export function seasonLabel(seasons) {
  const s = [...new Set(seasons)].filter(isInt).sort((a, b) => a - b)
  if (!s.length) return ''
  const pad = n => (n === 0 ? 'Specials' : `S${String(n).padStart(2, '0')}`)
  const runs = []
  for (const n of s) {
    const r = runs[runs.length - 1]
    if (r && n === r[1] + 1 && n !== 1) r[1] = n
    else runs.push([n, n])
  }
  return runs.map(([a, b]) => (a === b ? pad(a) : `${pad(a)}–${pad(b)}`)).join(', ')
}

function unitTitle(u) {
  if (u.title) return u.year && u.service === 'radarr' ? `${u.title} (${u.year})` : u.title
  return u.service === 'radarr' ? `Radarr movie ${u.arr_id}` : `Sonarr series ${u.arr_id}`
}

// `{title, sub}` for a group: one title (and its seasons), or several.
export function groupTitle(units) {
  const byTitle = new Map()
  for (const u of units) {
    const t = unitTitle(u)
    if (!byTitle.has(t)) byTitle.set(t, [])
    byTitle.get(t).push(u)
  }
  const titles = [...byTitle.keys()]
  const sub = titles.length === 1 && units[0].service === 'sonarr' ? seasonLabel(units.map(u => u.season)) : ''
  if (titles.length === 1) return { title: titles[0], sub, others: [] }
  return { title: titles[0], sub: '', others: titles.slice(1) }
}

// ── Groups ───────────────────────────────────────────────────────────────────

// Every group with its piles, reasons and score. `data` is the page's payload,
// `filter` the upload filter (whose upload counts; `show` is `filterGroups`').
export function buildGroups(data, prefs, filter) {
  const today = data.today
  const units = data.units || []
  const ctx = { today, prefs, recentSeasons: recentSeasons(units, today, prefs) }
  const classes = units.map(u => classifyUnit(u, ctx))
  const wi = Math.max(0, WINDOWS.indexOf(prefs.window))
  const rules = data.tracker_rules || {}
  const picked = pickedTrackers(data, filter)
  const counts = r => !picked.length || picked.includes(r.tracker)
  const clientOk = !!data.torrents?.ok
  const windowStart = today - prefs.window
  const since = uploadSince(data, prefs.window)
  const span = Math.max(1, today - (since ?? windowStart))

  const out = (data.groups || []).map((g, id) => {
    const us = g.units.map(i => ({ ...units[i], idx: i, c: classes[i] }))
    const bytes = us.reduce((s, u) => s + (u.bytes || 0), 0)
    const held = us.reduce((s, u) => s + (u.held || 0), 0)
    const copies = us.reduce((s, u) => s + (u.copies || 0), 0)
    const freed = Math.max(0, bytes - held) + (g.extra || 0)
    const regs = g.regs || []
    const live = regs.filter(r => !r.gone && !r.unknown)
    const reasons = []
    if (!clientOk && regs.length) reasons.push({ kind: 'client' })
    for (const r of live) {
      const min = rules[r.tracker]?.min_seed_days || 0
      if (min > 0 && isInt(r.seeding_time) && r.seeding_time < min * 86400) {
        reasons.push({ kind: 'hnr', tracker: r.tracker, days: Math.floor(r.seeding_time / 86400), min })
      }
      if (prefs.lastSeeders > 0 && isInt(r.seeders) && r.seeders > 0 && r.seeders <= prefs.lastSeeders) {
        reasons.push({ kind: 'seeders', tracker: r.tracker, seeders: r.seeders })
      }
    }
    const counted = live.filter(counts)
    const yieldBytes = counted.reduce((s, r) => s + (isInt(r.up?.[wi]) ? r.up[wi] : 0), 0)
    // Known only when the client answered for every torrent and each counted
    // one has a figure for the window: "couldn't ask" never reads as nothing.
    const yieldKnown = !regs.some(r => r.unknown) && counted.every(r => isInt(r.up?.[wi]))
    // Partly the lifetime-average stand-in from before the history began (P14).
    // A zero never is: the server reads a zero only from the client's facts.
    const yieldEstimated = counted.some(r => r.est?.[wi] === true)
    const addedDays = us.map(addedDay).filter(isInt)
    const regAdded = live.map(r => r.added_on).filter(v => isInt(v) && v > 0).map(v => Math.floor(v / 86400))
    const newest = addedDays.length ? Math.max(...addedDays) : regAdded.length ? Math.max(...regAdded) : null
    const ageDays = newest == null ? null : today - newest
    const lasts = us.map(u => u.c.last).filter(isInt)
    const unknown = us.some(u => u.c.cls === 'unknown')
    const guarded = us.filter(u => pileOf(prefs, u.c.cls) === 'protected')
    const pile = unknown ? 'unknown' : guarded.length || reasons.length ? 'protected' : 'candidate'
    // Held back only by a gate: the row names the gate, since its watch class
    // (Done, Shelf) is a candidate's.
    const gate = pile === 'protected' && !guarded.length ? reasons[0].kind : null
    const seeders = live.map(r => r.seeders).filter(isInt)
    return {
      id, units: us, ...groupTitle(us), bytes, held, copies, freed, extra: g.extra || 0,
      regs, live: live.length, gone: regs.filter(r => r.gone).length,
      trackers: [...new Set(live.map(r => r.tracker).filter(Boolean))],
      // Trackers it seeds on that the pick leaves out, and whether it seeds on
      // any the pick keeps (a title on none of them reads "not on …").
      outside: [...new Set(live.filter(r => !counts(r)).map(r => r.tracker).filter(Boolean))],
      onPicked: counted.length > 0,
      yieldBytes, yieldKnown, yieldEstimated, yieldSince: since, yieldSpan: span,
      minSeeders: seeders.length ? Math.min(...seeders) : null,
      ageDays, lastPlay: lasts.length ? Math.max(...lasts) : null,
      pile, reasons, gate,
      cls: groupClass(us, pile, prefs),
      score: null, keep: null,
    }
  })
  scoreCandidates(out.filter(g => g.pile === 'candidate'), prefs, today)
  return out
}

// The class a group is shown under: its most protective unit's, which for a
// candidate is the one its watch score comes from (the lowest priority).
// Between units alike in that, a fixed order: the more active watching first.
const SHOWN_FIRST = ['unknown', 'kept', 'seasonal', 'regular', 'inprogress', 'recent', 'upnext',
  'new', 'done', 'abandoned', 'shelf']
const LEVEL_RANK = { unknown: -1, never: 0, low: 1, normal: 2, high: 3 }
function groupClass(us, pile, prefs) {
  const pick = us.filter(u => pileOf(prefs, u.c.cls) === pile)
  const pool = pick.length ? pick : us
  const key = cls => [LEVEL_RANK[levelOf(prefs, cls)], SHOWN_FIRST.indexOf(cls)]
  return pool.reduce((a, u) => {
    const [la, oa] = key(a)
    const [lu, ou] = key(u.c.cls)
    return lu < la || (lu === la && ou < oa) ? u.c.cls : a
  }, pool[0]?.c.cls || 'unknown')
}

// Each class's movies and seasons and their bytes, over `groups`, for the
// page's table of classes: `{cls: {n, bytes}}`. And the groups each gate holds
// back on its own: `{gate: n}`.
export function classTally(groups) {
  const out = Object.fromEntries(Object.keys(CLASSES).map(k => [k, { n: 0, bytes: 0 }]))
  const gates = Object.fromEntries(Object.keys(GATES).map(k => [k, 0]))
  for (const g of groups) {
    for (const u of g.units) {
      const t = out[u.c.cls]
      if (t) { t.n += 1; t.bytes += u.bytes || 0 }
    }
    if (g.gate && g.gate in gates) gates[g.gate] += 1
  }
  return { classes: out, gates }
}

function scoreCandidates(cands, prefs, today) {
  const bySize = [...cands].sort((a, b) => a.freed - b.freed)
  const rank = new Map(bySize.map((g, i) => [g.id, i]))
  const w = prefs.weights
  const total = WEIGHT_KEYS.reduce((s, k) => s + (w[k] || 0), 0)
  for (const g of cands) {
    const n = cands.length
    const size = n > 1 ? 1 - rank.get(g.id) / (n - 1) : 0.5
    const watch = Math.max(...g.units.map(u => watchKeep(u, today, prefs)))
    const perMonth = g.freed > 0 ? (g.yieldBytes / g.freed) * (MONTH / g.yieldSpan) : 0
    const yld = clamp01(perMonth / YIELD_FULL_PER_MONTH)
    const age = g.ageDays == null ? 0.5 : clamp01(1 - g.ageDays / 1095)
    g.keep = { size, watch, yield: yld, age }
    g.score = total > 0
      ? 1 - WEIGHT_KEYS.reduce((s, k) => s + (w[k] || 0) * g.keep[k], 0) / total
      : 1 - size
  }
}

export function rankCandidates(groups) {
  return groups.filter(g => g.pile === 'candidate')
    .sort((a, b) => (b.score - a.score) || (b.freed - a.freed) || (a.id - b.id))
}

// The top of the ranking that reaches `goal` bytes: `{count, freed, reached}`.
export function goalCut(ranked, goal) {
  if (!(goal > 0)) return null
  let freed = 0
  for (let i = 0; i < ranked.length; i++) {
    freed += ranked[i].freed
    if (freed >= goal) return { count: i + 1, freed, reached: true }
  }
  return { count: ranked.length, freed, reached: false }
}

// `YYYY-MM-DD` as an epoch day.
export function isoDay(iso) {
  const t = Date.parse(`${iso}T00:00:00Z`)
  return Number.isFinite(t) ? Math.floor(t / 86400000) : null
}

// "3d", "5mo", "2y": how long ago an epoch day was.
export function agoText(today, day) {
  if (!isInt(day)) return null
  const d = Math.max(0, today - day)
  if (d < 1) return 'today'
  if (d < 60) return `${d}d`
  if (d < 730) return `${Math.floor(d / MONTH)}mo`
  return `${Math.floor(d / 365.25)}y`
}

// An epoch day as "Dec 13" (this year) or "Dec 13, 2025".
export function dayText(day, today) {
  if (!isInt(day)) return ''
  const d = new Date(day * 86400000)
  const m = MONTH_NAMES[d.getUTCMonth()].slice(0, 3)
  const sameYear = isInt(today) && new Date(today * 86400000).getUTCFullYear() === d.getUTCFullYear()
  return sameYear ? `${m} ${d.getUTCDate()}` : `${m} ${d.getUTCDate()}, ${d.getUTCFullYear()}`
}
