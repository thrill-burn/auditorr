// Prune's page rules (PRUNE P8, prompts/active/PRUNE.md §4). No React, so
// `backend_tests/test_prune_rules.py` runs them under node.
//
// The server sends facts (each unit's bytes, Plex plays, each group's torrents
// and their upload in each window) and never a score: the page classifies and
// ranks here, so a weight moved re-ranks at once. A delete never reads a score:
// the server reads every side again and goes by the facts (P20).
//
// **Protections first, weights second.** A group is a candidate only when every
// unit in it is, and nothing gates it. "Couldn't ask" is never "never watched"
// (P1): a unit Plex doesn't place is Unknown, and so is its group.

import { SIZE_UNITS, rangeBounds } from './listFilterRules.js'

export const FINISHED_PCT = 85            // Tautulli's default "watched" percent, the default
export const WINDOWS = [7, 30, 90, 180, 365]
export const PREFS_KEY = 'auditorr_prune_prefs'
// 2: the page opens on Custom (P21). Version 1's are read too (`normalizePrefs`).
export const PREFS_VERSION = 2
const MONTH = 30.44
// A title that uploads a quarter of its size a month is fully earning its keep.
export const YIELD_FULL_PER_MONTH = 0.25

export const PRESETS = {
  watched: { label: 'Watched',     weights: { size: 1, watch: 3, yield: 1, age: 1 } },
  seed:    { label: 'Seed-first',  weights: { size: 1, watch: 1, yield: 3, age: 0 } },
  space:   { label: 'Space saver', weights: { size: 3, watch: 1, yield: 1, age: 1 } },
}
export const WEIGHT_KEYS = ['size', 'watch', 'yield', 'age']

// Which options each ranking shows under it (P17), by the weight they belong
// to: Watched has the watch history's, Seed-first the upload's and seeding's,
// Space saver the size's, and Custom all of them. **An option that isn't on
// screen isn't applied** (`inUse`), so nothing narrows or re-ranks the list
// unseen. What protects a title (the class priorities and their numbers, last
// seeders, a tracker's minimum) is no option of a ranking: it holds in all of
// them, or changing the ranking would lift a protection the user set.
export const SECTIONS = {
  watched: ['watch'],
  seed:    ['yield'],
  space:   ['size'],
  custom:  ['watch', 'yield', 'size', 'age'],
}
export const sectionsOf = prefs => SECTIONS[prefs?.preset] || SECTIONS.custom

// What *Biggest by* measures: everything deleting the title frees, or that per
// library file, which tells an oversized film or episode from a long season.
export const SIZE_BY = ['title', 'file']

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

// The page opens on Custom, so every option is on screen (the user, 2026-12-17),
// with Watched's weights, so the order is the one the ranking was approved on.
export const DEFAULT_PREFS = {
  version: PREFS_VERSION,
  preset: 'custom',
  weights: { ...PRESETS.watched.weights },
  window: 90,
  sizeBy: 'title',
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
  if (!raw || typeof raw !== 'object' || ![1, PREFS_VERSION].includes(raw.version)) return p
  // Version 1 opened on Watched, and a change to anything else stored it with
  // the rest, so a stored Watched there isn't evidence anyone picked it: it
  // reads as Custom, with the same weights, once. Seed-first and Space saver
  // were picked, and stay.
  const preset = raw.version === 1 && raw.preset === 'watched' ? 'custom' : raw.preset
  if (preset === 'custom' || PRESETS[preset]) p.preset = preset
  if (WINDOWS.includes(raw.window)) p.window = raw.window
  if (SIZE_BY.includes(raw.sizeBy)) p.sizeBy = raw.sizeBy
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

// Whether the watch classes (their priorities and every number their rules
// use) are the defaults, and the prefs with them put back. Rank by, the window
// and the weights are left as they are, and so is last seeders, which is a
// seeding option and not a class's.
const CLASS_NUMBERS = Object.keys(THRESHOLDS).filter(k => k !== 'lastSeeders')

export function classesAtDefaults(prefs) {
  return CLASS_KEYS.every(k => levelOf(prefs, k) === CLASSES[k].level)
    && CLASS_NUMBERS.every(k => prefs[k] === THRESHOLDS[k][0])
}

export function withClassDefaults(prefs) {
  const p = { ...prefs, classes: { ...DEFAULT_PREFS.classes } }
  for (const k of CLASS_NUMBERS) p[k] = THRESHOLDS[k][0]
  return p
}

// ── The filters (P13, P17) ───────────────────────────────────────────────────
//
// Each ranking's own (`SECTIONS`):
//   Watched      `plays`: 'all', 'never', 'started' (not finished) or 'finished';
//                `idle`: at least this many months since the last play, or since
//                it was added when never played (0 is any)
//   Seed-first   `trackers`: whose upload counts, [] for every tracker;
//                `show`: 'all', 'some' upload in the window, 'none', or 'not'
//                seeding there at all
//   Space saver  `size`: a min–max range, as File Explorer's
//
// Picked on the page, since they change day to day (the user, 2026-12-14: whose
// upload counts was a tick box per tracker in Settings). It's sessionStorage,
// like Triage's and Cleanup's filters (#28): this page leads to deletes, and a
// pick left from last week must not hide titles.
export const FILTER_KEY = 'auditorr_prune_filter'
export const SHOW_PLAYS = ['all', 'never', 'started', 'finished']
export const IDLE_MONTHS = [0, 3, 6, 12, 24]
export const SHOW_UPLOAD = ['all', 'some', 'none', 'not']
export const SIZE_FIELD = { key: 'size', kind: 'range', label: 'Size', units: SIZE_UNITS, defaultUnit: 'GB' }
const NO_SIZE = { min: '', max: '', unit: SIZE_FIELD.defaultUnit }

export function normalizeFilter(raw) {
  const f = { plays: 'all', idle: 0, trackers: [], show: 'all', size: { ...NO_SIZE } }
  if (!raw || typeof raw !== 'object') return f
  if (SHOW_PLAYS.includes(raw.plays)) f.plays = raw.plays
  if (IDLE_MONTHS.includes(raw.idle)) f.idle = raw.idle
  if (Array.isArray(raw.trackers)) {
    f.trackers = [...new Set(raw.trackers.filter(t => typeof t === 'string' && t))]
  }
  if (SHOW_UPLOAD.includes(raw.show)) f.show = raw.show
  if (raw.size && typeof raw.size === 'object') {
    for (const k of ['min', 'max']) if (typeof raw.size[k] === 'string') f.size[k] = raw.size[k]
    if (raw.size.unit in SIZE_UNITS) f.size.unit = raw.size.unit
  }
  return f
}

// The prefs and filter the page runs on: what the ranking's own options say,
// and the default for every option it doesn't show. Both are stored whole, so
// going back to a ranking finds its options as they were left.
export function inUse(prefs, filter) {
  const on = new Set(sectionsOf(prefs))
  const f = normalizeFilter(filter)
  const none = normalizeFilter(null)
  const pick = (key, names) => Object.fromEntries(names.map(n => [n, (on.has(key) ? f : none)[n]]))
  return {
    prefs: {
      ...prefs,
      window: on.has('yield') ? prefs.window : DEFAULT_PREFS.window,
      sizeBy: on.has('size') ? prefs.sizeBy : DEFAULT_PREFS.sizeBy,
    },
    filter: { ...pick('watch', ['plays', 'idle']), ...pick('yield', ['trackers', 'show']), ...pick('size', ['size']) },
  }
}

// Whether a filter hides any title. Whose upload counts isn't one: it changes a
// figure, never the list.
export function isFiltered(filter) {
  const f = normalizeFilter(filter)
  return f.plays !== 'all' || f.idle > 0 || f.show !== 'all' || rangeBounds(SIZE_FIELD, f.size) != null
}
export const onWatch = filter => (filter?.plays || 'all') !== 'all' || filter?.idle > 0
export const withoutFilters = filter => ({ ...normalizeFilter(null), trackers: normalizeFilter(filter).trackers })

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

// The groups the filter keeps. A title whose figure isn't known passes none of
// them (P1): a torrent the client couldn't be asked about hasn't uploaded
// nothing, and an Unknown title hasn't gone unplayed.
export function filterGroups(groups, filter) {
  const f = normalizeFilter(filter)
  const size = rangeBounds(SIZE_FIELD, f.size)
  if (!isFiltered(f)) return groups
  return groups.filter(g => {
    if (f.plays !== 'all' && g.playState !== f.plays) return false
    if (f.idle > 0 && !(isInt(g.idle) && g.idle >= f.idle * MONTH)) return false
    if (f.show === 'some' && !(g.yieldBytes > 0)) return false
    if (f.show === 'none' && !(g.yieldKnown && g.yieldBytes === 0)) return false
    if (f.show === 'not' && !(g.seedingKnown && !g.seeding)) return false
    if (size && ((size.lo != null && g.measure < size.lo) || (size.hi != null && g.measure > size.hi))) return false
    return true
  })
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

// A season watched through once: every episode finished, and none finished
// again `gap` days or more after its first time. However long that took (a
// pilot, then the rest a month later), it's one watch, never Regular (P16
// amendment 1).
// Only what's certain: a play with no episode number can't say which came
// back, and a season with an episode unfinished could be a sitcom rewatched at
// random, so both stay Regular by their span. A resume the next day isn't a
// second watch, which is why a repeat needs the gap.
function onePass(unit, completed, done, of, gap) {
  if (unit.service !== 'sonarr' || done < of) return false
  const first = new Map(), latest = new Map()
  for (const [day, , ep] of completed) {
    if (ep == null) return false
    if (!first.has(ep) || day < first.get(ep)) first.set(ep, day)
    if (!latest.has(ep) || day > latest.get(ep)) latest.set(ep, day)
  }
  for (const [ep, day] of first) if (latest.get(ep) - day >= gap) return false
  return true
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
  const plays = unit.plays || []
  const pct = finishedPct(prefs)
  const completed = plays.filter(p => (p[1] ?? 0) >= pct)
  const last = maxDay(plays)
  const [done, of] = finishedOf(unit, completed)
  let best = null
  for (const p of plays) if (isInt(p[1]) && (best == null || p[1] > best)) best = p[1]
  const spanDays = span(completed)
  const out = (cls, note = null) => ({ cls, last, note, finished: done, of, best, span: spanDays })
  if (unit.kept) return out('kept', unit.kept)
  if (completed.length) {
    // Regular first: a show watched all year is also watched every December.
    const lastDone = maxDay(completed)
    if (spanDays >= prefs.regularGapDays && today - lastDone <= prefs.regularMonths * MONTH
        && !onePass(unit, completed, done, of, prefs.regularGapDays)) {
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

// ── Ignored and deleted titles (P18, P19) ────────────────────────────────────
//
// What the user has ignored is kept on the server, as entries of units: a row's
// own, or a whole show (a season of null), which covers the seasons it doesn't
// have yet. `prune.covers` and `prune.ignored_by` are the same rule, since a
// delete refuses an ignored title too; the tests hold the two together.

// `[connection id, service, arr id, season]`, as the server names a unit.
export const unitId = u => [u.connection_id, u.service, u.arr_id, u.season ?? null]

const covers = (entryUnits, [conn, service, arr, season]) => (entryUnits || []).some(e =>
  e[0] === conn && e[1] === service && e[2] === arr && (e[3] === season || (service === 'sonarr' && e[3] == null)))

// The first entry naming any of a group's units, or null: a group goes whole,
// so one ignored season takes the pack it's in off the list.
export const ignoredBy = (entries, ids) =>
  (entries || []).find(e => ids.some(id => covers(e.units, id))) || null

// What ignoring these groups posts, one entry each.
export const ignoreEntries = groups => groups.map(g => ({
  units: g.unitIds, title: g.others.length ? `${g.title} and ${g.others.length} more` : g.title, sub: g.sub,
}))

// And ignoring every season of the shows among them, the ones to come too.
export function showEntries(groups) {
  const out = new Map()
  for (const g of groups) {
    for (const u of g.units) {
      if (u.service === 'sonarr' && !out.has(seriesKey(u))) {
        out.set(seriesKey(u), { units: [[u.connection_id, u.service, u.arr_id, null]], title: unitTitle(u), sub: 'Whole show' })
      }
    }
  }
  return [...out.values()]
}

// The ignored entries as the page lists them, newest first, each with what the
// titles it keeps off the list would free. One whose title has left the library
// is listed with nothing, so it can still be put back.
export function ignoredRows(entries, groups) {
  const off = groups.filter(g => g.pile === 'ignored')
  return [...(entries || [])].reverse().map(e => {
    const mine = off.filter(g => g.unitIds.some(id => covers(e.units, id)))
    return { ...e, titles: mine.length, freed: mine.reduce((s, g) => s + g.freed, 0) }
  })
}

// What a selection holds, read only from the rows on screen: an action never
// touches one it doesn't show (#28). Keys are `g:`, `i:` and `d:` for a title,
// an ignored entry and a deleted title. `blocked` titles can be ignored, not
// deleted: they're protected, or Plex can't place them.
export function selectionOf(selected, groups, ignored, pruned) {
  const titles = groups.filter(g => selected.has(g.key))
  const candidates = titles.filter(g => g.pile === 'candidate')
  return {
    titles, candidates, blocked: titles.length - candidates.length,
    freed: candidates.reduce((s, g) => s + g.freed, 0),
    shows: showEntries(titles),
    ignored: ignored.filter(e => selected.has(`i:${e.id}`)),
    pruned: pruned.filter(r => selected.has(`d:${r.id}`)),
  }
}

// ── Leaving Soon (P21) ───────────────────────────────────────────────────────
//
// A collection in Plex holding the top candidates, so the people who watch can
// see what may go. The ranking is this page's, so the page sends the list, and
// Plex changes only when the user presses Update. `data.leaving` is what the
// last update put there: `{titles: [{units, title, sub, since, found}], size,
// updated_at, collections, problems}`.

export const LEAVING_SIZES = [10, 20, 50, 100]
export const LEAVING_SIZE = 20

// What Update posts: the first `n` candidates as ranked and filtered on screen.
export const leavingTitles = (ranked, n) => ignoreEntries(ranked.slice(0, n))

// When each unit went in, `{unit as JSON: since}`, the earliest where a unit is
// in two stored titles.
export function leavingSince(state) {
  const out = new Map()
  for (const t of state?.titles || []) {
    for (const u of t.units || []) {
      const k = JSON.stringify(u)
      if (t.since && (!out.has(k) || t.since < out.get(k))) out.set(k, t.since)
    }
  }
  return out
}

// A group's: the earliest of its units', or null when none is in it.
export function groupLeaving(g, since) {
  let best = null
  for (const id of g.unitIds) {
    const s = since.get(JSON.stringify(id))
    if (s && (best == null || s < best)) best = s
  }
  return best
}

// How what's in Plex compares with the top `n` now. `left`: stored titles no
// longer in the top `n` that are still in the library (the next update takes
// them out). `fresh`: titles in the top `n` that aren't in it yet. `gone`:
// stored titles no longer in the library at all (deleted, or the arr dropped
// them). `missing`: stored titles Plex couldn't find, so they aren't in it.
// A stored title and a group are the same title when they share a unit,
// since a group can re-form as torrents come and go.
export function leavingDiff(state, ranked, n, groups) {
  const titles = state?.titles || []
  const top = new Set(ranked.slice(0, n).flatMap(g => g.unitIds.map(u => JSON.stringify(u))))
  const known = new Set(groups.flatMap(g => g.unitIds.map(u => JSON.stringify(u))))
  const ids = t => (t.units || []).map(u => JSON.stringify(u))
  const stored = new Set(titles.flatMap(ids))
  return {
    left: titles.filter(t => ids(t).some(k => known.has(k)) && !ids(t).some(k => top.has(k))).length,
    fresh: ranked.slice(0, n).filter(g => !g.unitIds.some(u => stored.has(JSON.stringify(u)))).length,
    gone: titles.filter(t => !ids(t).some(k => known.has(k))).length,
    missing: titles.filter(t => t.found === false).length,
  }
}

// ── Groups ───────────────────────────────────────────────────────────────────

// Every group with its piles, reasons and score. `data` is the page's payload,
// `filter` the upload filter (whose upload counts; `show` is `filterGroups`').
// A title deleted since the last scan (`data.gone`) is left out: the scan's
// facts still hold it.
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
  const goneUnits = new Set((data.gone || []).map(u => JSON.stringify(u)))

  const out = (data.groups || []).map((g, id) => {
    const us = g.units.map(i => ({ ...units[i], idx: i, c: classes[i] }))
    const unitIds = us.map(unitId)
    if (goneUnits.size && unitIds.some(u => goneUnits.has(JSON.stringify(u)))) return null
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
    const last = lasts.length ? Math.max(...lasts) : null
    const files = us.reduce((s, u) => s + (u.files || 0), 0)
    const unknown = us.some(u => u.c.cls === 'unknown')
    const guarded = us.filter(u => pileOf(prefs, u.c.cls) === 'protected')
    const pile = ignoredBy(data.ignored, unitIds) ? 'ignored'
      : unknown ? 'unknown' : guarded.length || reasons.length ? 'protected' : 'candidate'
    // Held back only by a gate: the row names the gate, since its watch class
    // (Done, Shelf) is a candidate's.
    const gate = pile === 'protected' && !guarded.length ? reasons[0].kind : null
    // What's said about its seeding is about the trackers whose upload counts.
    const seeders = counted.map(r => r.seeders).filter(isInt)
    const seedTimes = counted.map(r => r.seeding_time).filter(isInt)
    return {
      id, key: `g:${JSON.stringify(unitIds[0])}`, unitIds,
      units: us, ...groupTitle(us), bytes, held, copies, freed, extra: g.extra || 0,
      regs, live: live.length, gone: regs.filter(r => r.gone).length,
      trackers: [...new Set(live.map(r => r.tracker).filter(Boolean))],
      // Trackers it seeds on that the pick leaves out, and whether it seeds on
      // any the pick keeps (a title on none of them reads "not on …").
      outside: [...new Set(live.filter(r => !counts(r)).map(r => r.tracker).filter(Boolean))],
      onPicked: counted.length > 0,
      yieldBytes, yieldKnown, yieldEstimated, yieldSince: since, yieldSpan: span,
      seeding: counted.some(r => isSeeding(r.state)), seedingKnown: !regs.some(r => r.unknown),
      seedOn: [...new Set(counted.map(r => r.tracker).filter(Boolean))],
      seedDays: seedTimes.length ? Math.floor(Math.max(...seedTimes) / 86400) : null,
      minSeeders: seeders.length ? Math.min(...seeders) : null,
      ageDays, lastPlay: last,
      // Days since the last play, or never played, since it was added.
      idle: unknown ? null : last != null ? Math.max(0, today - last) : ageDays,
      playState: unknown ? null : playState(us),
      // The size it's ranked, filtered and compared by (*Biggest by*).
      files, measure: prefs.sizeBy === 'file' ? freed / Math.max(1, files) : freed,
      pile, reasons, gate,
      cls: groupClass(us, pile, prefs),
      score: null, keep: null,
    }
  }).filter(Boolean)
  scoreCandidates(out.filter(g => g.pile === 'candidate'), prefs, today)
  return out
}

// The client's states that aren't seeding (`sources.torrent_status` is the
// scan's rule). A state it didn't give reads as seeding, as a torrent it lists.
const isSeeding = state => !state || !(/^(paused|stopped|error|missing|downloading)/i.test(state) || /DL$/.test(state))

// A group's plays in a word: every title unplayed, every title finished, or
// somewhere between.
function playState(us) {
  if (us.every(u => !u.plays?.length)) return 'never'
  return us.every(u => isInt(u.c.finished) && u.c.finished >= u.c.of) ? 'finished' : 'started'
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
  const bySize = [...cands].sort((a, b) => a.measure - b.measure)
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

// ── Against the rest of the library (P17) ────────────────────────────────────
//
// A row's badges say what put it on the list, each by where the title stands
// among every title the page knows (protected ones too), never only among the
// candidates. A figure is badged when it's in the furthest `STANDS_OUT` percent
// the way the ranking reads it: the biggest, longest unplayed, lowest upload for
// its size, oldest. A factor whose weight is off ranks nothing, so it's no
// badge. Two are badged wherever they stand: how long it's gone unplayed, since
// its watch class is what made it a candidate, and any factor weighted High,
// since that's what the list is in order of.

export const STANDS_OUT = 25
export const FAR_OUT = 10
const MIN_POOL = 20      // fewer titles than this, and a percentage says nothing

const sorted = xs => xs.filter(isInt).sort((a, b) => a - b)
const median = xs => (xs.length ? xs[Math.floor((xs.length - 1) / 2)] : null)

// How many of a sorted list are below `v` (or, `orEqual`, at or below it).
function below(xs, v, orEqual) {
  let a = 0, b = xs.length
  while (a < b) { const m = (a + b) >> 1; if (xs[m] < v || (orEqual && xs[m] === v)) a = m + 1; else b = m }
  return a
}

// "Among the furthest N%": the share at least as far out as `v`, so titles that
// tie all read the same. Null when there's too little to compare with.
function standing(xs, v, lowest = false) {
  if (xs.length < MIN_POOL || !isInt(v)) return null
  const n = lowest ? below(xs, v, true) : xs.length - below(xs, v)
  return { top: Math.max(1, Math.ceil(n / xs.length * 100)), n: xs.length }
}

const perSize = g => g.yieldBytes / Math.max(1, g.freed)

// Each figure over every group, sorted: pass every group, not the filtered ones.
export function libraryStats(groups) {
  const up = groups.filter(g => g.onPicked && g.yieldKnown)
  return {
    n: groups.length,
    size: sorted(groups.map(g => g.measure)),
    idle: sorted(groups.map(g => g.idle)),
    age: sorted(groups.map(g => g.ageDays)),
    rate: sorted(up.map(perSize)),
    up: sorted(up.map(g => g.yieldBytes)),
  }
}

const times = x => (x >= 10 ? String(Math.round(x)) : x.toFixed(1))
const windowText = (g, prefs, today) => (g.yieldSince != null ? `since ${dayText(g.yieldSince, today)}` : `in ${prefs.window}d`)
const pickedName = picked => (picked.length === 1 ? picked[0] : 'the trackers picked')

// `[{key, text, stand, far, title}]` for a candidate, the ranking's heaviest
// factor first. `stand` is where it stands ("biggest 3%") or null, `far` whether
// that's the furthest `FAR_OUT` percent, and `title` the comparison in full.
export function badges(g, lib, prefs, today, picked, bytes) {
  const out = []
  const add = (key, text, s, word, what) => {
    const on = s && s.top <= STANDS_OUT
    out.push({
      key, text, stand: on ? `${word} ${s.top}%` : null, far: !!on && s.top <= FAR_OUT,
      title: s ? `${what} ${s.top}% of the ${s.n.toLocaleString()} titles compared.` : undefined,
    })
  }
  const w = prefs.weights
  const shown = (k, s) => w[k] === 3 || (s && s.top <= STANDS_OUT)

  const idle = standing(lib.idle, g.idle)
  const never = g.lastPlay == null
  add('watch', g.idle == null ? 'Never played'
    : g.idle < 1 ? (never ? 'Never played' : 'Played today')
    : `${never ? 'Never' : 'Not'} played in ${agoText(g.idle, 0)}`,
  idle, 'longest', never
    ? 'Counted from when it was added, as long unplayed as the top'
    : 'As long unplayed as the top')

  if (w.yield > 0) {
    if (g.seedingKnown && !g.seeding) {
      out.push({ key: 'yield', text: picked.length && g.live && !g.onPicked ? `Not on ${pickedName(picked)}` : 'Not seeding', stand: null, far: false })
    } else if (g.yieldKnown) {
      const s = standing(lib.rate, perSize(g), true)
      const zero = g.yieldBytes === 0
      if (zero || shown('yield', s)) {
        add('yield', zero ? `No upload ${windowText(g, prefs, today)}`
          : `${g.yieldEstimated ? '≈' : ''}${bytes(g.yieldBytes)} up ${windowText(g, prefs, today)}`,
        s, 'lowest', "Its upload for its size is in the bottom")
      }
    }
  }
  if (w.size > 0) {
    const s = standing(lib.size, g.measure)
    const mid = median(lib.size)
    if (shown('size', s) && mid > 0) {
      add('size', prefs.sizeBy === 'file' ? `${bytes(g.measure)} a file` : `${times(g.measure / mid)}× typical size`,
        s, 'biggest', prefs.sizeBy === 'file' ? 'Its size per file is in the top' : 'Its size is in the top')
    }
  }
  // Never played counts from when it was added, so its age is said already.
  if (w.age > 0 && !never) {
    const s = standing(lib.age, g.ageDays)
    if (g.ageDays != null && shown('age', s)) add('age', `Added ${agoText(g.ageDays, 0)} ago`, s, 'oldest', 'In the library as long as the top')
  }
  const order = ['watch', 'yield', 'size', 'age']
  return out.sort((a, b) => ((w[b.key] || 0) - (w[a.key] || 0)) || (order.indexOf(a.key) - order.indexOf(b.key)))
}

// What a badge is measured against, in a sentence: the library's medians.
export function typicalText(lib, prefs, bytes) {
  if (lib.n < MIN_POOL) return null
  const parts = []
  const size = median(lib.size), idle = median(lib.idle), up = median(lib.up), age = median(lib.age)
  if (size != null) parts.push(`is ${bytes(size)}${prefs.sizeBy === 'file' ? ' a file' : ''}`)
  if (idle != null) parts.push(`has gone ${durationText(idle)} unplayed`)
  if (up != null) parts.push(`uploaded ${up > 0 ? bytes(up) : 'nothing'} in ${prefs.window} days`)
  if (age != null) parts.push(`was added ${durationText(age)} ago`)
  if (!parts.length) return null
  return `A typical title here ${parts.length > 1 ? `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}` : parts[0]}.`
}

// ── A candidate in a sentence or two (P17) ───────────────────────────────────

const count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? '' : 's'}`

// The plays: how far anyone got, and when.
function playsText(u, today) {
  const c = u.c
  const last = isInt(c.last) ? whenText(c.last, today) : null
  if (last == null) {
    const added = addedDay(u)
    return added == null ? "Nobody's played it, and when it was added isn't known."
      : `Nobody's played it since it was added ${whenText(added, today)}.`
  }
  const whole = c.finished >= c.of
  if (u.service === 'sonarr') {
    return `${whole ? 'Every episode' : `${Math.min(c.finished ?? 0, c.of)} of ${count(c.of, 'episode')}`} finished, last played ${last}.`
  }
  return whole ? `Watched to the end, last played ${last}.`
    : `Started but not finished${isInt(c.best) ? ` (${c.best}% in)` : ''}, last played ${last}.`
}

// When it was added. A file newer than the last play replaced the one that was
// watched (an upgrade, a title added again), which is said, or "last played in
// March, added in May" reads as a mistake. A title never played has it already.
function addedText(g, u, today) {
  if (g.lastPlay == null || g.ageDays == null) return null
  const day = today - g.ageDays
  const when = whenText(day, today)
  const what = day <= g.lastPlay || when === whenText(g.lastPlay, today) ? 'Added'
    : u.service === 'sonarr' ? 'Its newest file was added' : 'This copy was added'
  return `${what} ${when}.`
}

// Its torrents: where they seed, for how long, with how many seeders, and what
// they uploaded in the window.
function seedText(g, prefs, today, picked, bytes) {
  if (!g.seedingKnown) return null
  if (!g.onPicked) return `It isn't seeding${picked.length && g.live ? ` on ${pickedName(picked)}` : ''}.`
  const many = g.seedOn.length > 1
  const on = many ? ` on ${count(g.seedOn.length, 'tracker')}` : g.seedOn.length ? ` on ${g.seedOn[0]}` : ''
  const long = g.seedDays != null ? ` ${g.seeding ? 'for' : 'after seeding'} ${durationText(g.seedDays)}` : ''
  const peers = g.minSeeders == null ? ''
    : many ? ` with ${g.minSeeders.toLocaleString()} or more seeders on each` : ` with ${count(g.minSeeders, 'seeder')}`
  const up = !g.yieldKnown ? '' : `, and uploaded ${g.yieldBytes > 0 ? `${g.yieldEstimated ? 'about ' : ''}${bytes(g.yieldBytes)}` : 'nothing'} ${
    g.yieldSince != null ? `since ${dayText(g.yieldSince, today)}` : `in the last ${prefs.window} days`}`
  return `${g.seeding ? "It's been seeding" : "It's stopped"}${on}${long}${peers}${up}.`
}

// `g`'s summary. A group of several seasons is told by the one it's shown under.
export function summaryText(g, prefs, today, picked, bytes) {
  const u = g.units.find(x => x.c.cls === g.cls) || g.units[0]
  const plays = playsText(u, today)
  const of = g.units.length > 1 && u.service === 'sonarr' ? `${seasonLabel([u.season])}: ${plays}` : plays
  return [of, addedText(g, u, today), seedText(g, prefs, today, picked, bytes)].filter(Boolean).join(' ')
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
  if (d < 731) return `${Math.floor(d / MONTH)}mo`   // 730 days is 1.998 years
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

// How long a number of days is, in words: "12 days", "14 months", "2 years".
export function durationText(days) {
  if (days < 1) return 'less than a day'
  if (days < 60) return count(Math.floor(days), 'day')
  if (days < 731) return count(Math.floor(days / MONTH), 'month')
  return count(Math.floor(days / 365.25), 'year')
}

// When an epoch day was, in a sentence: "today", "12 days ago", "in March 2025".
export function whenText(day, today) {
  const d = Math.max(0, today - day)
  if (d < 1) return 'today'
  if (d < 60) return `${count(d, 'day')} ago`
  const [y, , m] = ymd(day)
  return `in ${MONTH_NAMES[m]} ${y}`
}
