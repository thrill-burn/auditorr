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
// 3: the page opens on Watched (P23). Older ones are read too (`normalizePrefs`).
export const PREFS_VERSION = 3
const MONTH = 30.44
// A title that uploads a quarter of its size a month is fully earning its keep.
export const YIELD_FULL_PER_MONTH = 0.25

export const PRESETS = {
  watched: { label: 'Watched',     weights: { size: 1, watch: 3, yield: 1, age: 1 } },
  seed:    { label: 'Seed-first',  weights: { size: 1, watch: 1, yield: 3, age: 0 } },
  space:   { label: 'Space saver', weights: { size: 3, watch: 1, yield: 1, age: 1 } },
}
export const WEIGHT_KEYS = ['size', 'watch', 'yield', 'age']
// Off, Low or High: a thing doesn't matter, matters a little, or matters a lot.
// High is three of Low, the scale the rankings above were approved on. There
// was a Normal (2), which none of them used.
export const WEIGHTS = [0, 1, 3]

// What *Size by* measures: everything deleting the title frees, or that per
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
// user picks another (P16): `never` keeps it protected, and `low` and
// `high` make it a candidate, `low` counting half as much. `fixed` classes
// take none: Unknown is never a candidate ("couldn't ask" is never "never
// watched", P1), and Kept is the user's own keep label or tag.
export const CLASSES = {
  unknown:    { label: 'Unknown',          fixed: 'unknown' },
  kept:       { label: 'Kept',             fixed: 'protected' },
  regular:    { label: 'Regular',          level: 'never' },
  seasonal:   { label: 'Seasonal',         level: 'never' },
  upnext:     { label: 'Up next',          level: 'never' },
  new:        { label: 'New',              level: 'never' },
  shelf:      { label: 'Shelf',            level: 'low' },
  recent:     { label: 'Watched recently', level: 'never' },
  done:       { label: 'Done',             level: 'low' },
  inprogress: { label: 'In progress',      level: 'never' },
  abandoned:  { label: 'Abandoned',        level: 'high' },
}
export const LEVELS = ['never', 'low', 'high']
export const CLASS_KEYS = Object.keys(CLASSES).filter(k => !CLASSES[k].fixed)
// How strongly a candidate's watch history says prune: from `SAYS_LEAST` up to
// 1 as it goes unplayed (or, never played, sits in the library) for
// `STALE_DAYS`, and half that for a Low class. So High is 0.4–1 and Low 0.2–0.5:
// the priority nearly always decides, but a Low title left for two years does
// pass a High one put down three months ago.
const LEVEL_SAYS = { low: 0.5, high: 1 }
const SAYS_LEAST = 0.4
export const STALE_DAYS = 730

// Watched, the order the ranking was approved on. Every option is on screen in
// every ranking (P23), so none of them needs Custom to be seen.
export const DEFAULT_PREFS = {
  version: PREFS_VERSION,
  preset: 'watched',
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
  if (!raw || typeof raw !== 'object' || ![1, 2, PREFS_VERSION].includes(raw.version)) return p
  if (raw.preset === 'custom' || PRESETS[raw.preset]) p.preset = raw.preset
  if (WINDOWS.includes(raw.window)) p.window = raw.window
  if (SIZE_BY.includes(raw.sizeBy)) p.sizeBy = raw.sizeBy
  for (const [k, [, lo, hi]] of Object.entries(THRESHOLDS)) {
    if (isInt(raw[k]) && raw[k] >= lo && raw[k] <= hi) p[k] = Math.round(raw[k])
  }
  // Prefs stored before P16 have no classes: each takes its default.
  if (raw.classes && typeof raw.classes === 'object') {
    for (const k of CLASS_KEYS) {
      // There was a Normal between Low and High (P16), Done's and Shelf's
      // default. They're Low now, so a stored Normal is too.
      const v = raw.classes[k] === 'normal' ? 'low' : raw.classes[k]
      if (LEVELS.includes(v)) p.classes[k] = v
    }
  }
  if (p.preset === 'custom' && raw.weights && typeof raw.weights === 'object') {
    for (const k of WEIGHT_KEYS) {
      const w = raw.weights[k]
      // A stored Normal (2) reads as High, the nearer: 1.5 times it, where Low is half.
      if (isInt(w) && w >= 0 && w <= 3) p.weights[k] = WEIGHTS[Math.min(2, Math.round(w))]
    }
    // Version 2 opened on Custom, and a change to anything else stored it with
    // the rest, so Custom at the weights it opened with isn't evidence anyone
    // picked it. It reads as Watched, which ranks the same. A weight moved is.
    if (raw.version < 3 && WEIGHT_KEYS.every(k => p.weights[k] === PRESETS.watched.weights[k])) p.preset = 'watched'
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
  if (!WEIGHT_KEYS.includes(key) || !WEIGHTS.includes(value)) return prefs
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

// ── The filters (P13, P17, P23) ──────────────────────────────────────────────
//
//   `plays`     'all', 'never', 'started' (not finished) or 'finished'
//   `idle`      at least this many months since the last play, or since it was
//               added when never played (0 is any)
//   `trackers`  whose upload counts, [] for every tracker
//   `show`      'all', 'some' upload in the window, 'none', or 'not' seeding
//               there at all
//   `size`      a min–max range, as File Explorer's
//
// All of them are on screen in every ranking and hold in every one (P23): each
// ranking used to show and apply only its own.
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
// priority (`LEVEL_SAYS`), by how long nobody's touched it. An unknown idle
// time counts as half of `STALE_DAYS`. A protected
// class says keep it outright, though a candidate group never holds one.
export function watchKeep(unit, today, prefs) {
  const says = LEVEL_SAYS[levelOf(prefs, unit.c.cls)]
  if (says == null) return 1
  const idle = idleDays(unit, today)
  return 1 - says * (SAYS_LEAST + (1 - SAYS_LEAST) * (idle == null ? 0.5 : clamp01(idle / STALE_DAYS)))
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

// Whether a title can be deleted when it's picked by hand (P23): a candidate, or
// one that only its watch class protects, since the user picking that one title
// says more about it than its class does. What isn't theirs to wave away stays:
// a keep label or tag, a title Plex can't place (P1), and every seeding gate.
// The server never reads a class, and checks all of those again itself (P20).
export const deletable = g => g.pile === 'candidate'
  || (g.pile === 'protected' && !g.reasons.length && g.units.every(u => u.c.cls !== 'kept'))

// What a selection holds, read only from the rows on screen: an action never
// touches one it doesn't show (#28). Keys are `g:`, `i:` and `d:` for a title,
// an ignored entry and a deleted title. `doomed` can be deleted, `byHand` of
// them protected by their watch class alone, and the `blocked` rest only ignored.
export function selectionOf(selected, groups, ignored, pruned) {
  const titles = groups.filter(g => selected.has(g.key))
  const doomed = titles.filter(deletable)
  return {
    titles, doomed, blocked: titles.length - doomed.length,
    byHand: doomed.filter(g => g.pile !== 'candidate'),
    freed: doomed.reduce((s, g) => s + g.freed, 0),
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
  const levels = Object.fromEntries(Object.keys(CLASSES).map(k => [k, LEVEL_RANK[levelOf(prefs, k)]]))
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
    const us = g.units.map(i => ({ ...units[i], idx: i, c: classes[i], level: levels[classes[i].cls] }))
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
      // The size it's ranked, filtered and compared by (*Size by*).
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

// A torrent's state in a word, for the opened row.
export function regStateText(state) {
  if (!state) return 'Seeding'
  if (/^moving/i.test(state)) return 'Moving'
  if (/^checking/i.test(state)) return 'Checking'
  if (/^missing/i.test(state)) return 'Files missing'
  if (/^error/i.test(state)) return 'Errored'
  if (/^queuedUP/i.test(state)) return 'Queued to seed'
  if (/^(paused|stopped)/i.test(state)) return 'Stopped'
  return isSeeding(state) ? 'Seeding' : 'Downloading'
}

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
const LEVEL_RANK = { unknown: -1, never: 0, low: 1, high: 2 }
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
    // Of a pack, its lowest priority's units speak for it, as they name its class.
    const level = Math.min(...g.units.map(u => u.level))
    const watch = Math.max(...g.units.filter(u => u.level === level).map(u => watchKeep(u, today, prefs)))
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

// ── Finding a title (P23) ────────────────────────────────────────────────────

// Case, accents and punctuation don't count: "amelie" finds Amélie, and
// "its" It's.
const fold = s => String(s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase()
  .replace(/['’.]/g, '').replace(/[^\p{L}\p{N}]+/gu, ' ').trim()

// A group's text: every title in it and each season, so "ridgeback s02" finds
// the pack whose row reads S01–S03. Kept, since each keystroke asks it again.
const texts = new WeakMap()
function textOf(g) {
  let t = texts.get(g)
  if (t == null) {
    t = fold([g.title, ...g.others, g.sub, ...g.units.map(u => (u.service === 'sonarr' ? seasonLabel([u.season]) : ''))].join(' '))
    texts.set(g, t)
  }
  return t
}

const words = q => fold(q).split(' ').filter(Boolean)
const hits = (text, ws) => ws.every(w => text.includes(w))

// The groups every word of `q` is in, in their own order: a search finds rows,
// and never re-ranks them. And how many ignored entries it would have found.
export function searchGroups(groups, q) {
  const ws = words(q)
  return ws.length ? groups.filter(g => hits(textOf(g), ws)) : groups
}
export function searchIgnored(rows, q) {
  const ws = words(q)
  return ws.length ? rows.filter(e => hits(fold(`${e.title} ${e.sub}`), ws)) : []
}

// ── The table (P23) ──────────────────────────────────────────────────────────
//
// Every title on one table, a value in each column. `first` is the way a
// column sorts on its first click: the prune-ward end up. `value` is what it
// sorts by, null where it isn't known, which sorts last both ways and is never
// 0 (P1). `width` is its width in px; Title takes what's left, at least its own.

export const COLUMNS = [
  { key: 'pick',    width: 34 },
  { key: 'rank',    width: 76 },
  { key: 'title',   width: 220, first: 'asc',  value: g => fold(`${g.title} ${g.sub}`) },
  { key: 'state',   width: 122, first: 'desc', value: stateOrder },
  { key: 'size',    width: 78,  first: 'desc', value: g => g.measure },
  { key: 'idle',    width: 94,  first: 'desc', value: g => g.idle },
  { key: 'watched', width: 74,  first: 'asc',  value: g => watchedOf(g)?.share ?? null },
  { key: 'upload',  width: 92,  first: 'asc',  value: g => (g.yieldKnown ? g.yieldBytes : null) },
  { key: 'seeders', width: 64,  first: 'desc', value: g => g.minSeeders },
  { key: 'seeded',  width: 60,  first: 'desc', value: g => g.seedDays },
  { key: 'age',     width: 60,  first: 'desc', value: g => g.ageDays },
]
const COLUMN = Object.fromEntries(COLUMNS.map(c => [c.key, c]))

// What a narrow table gives up, first to last. Each stays in the opened row;
// State is written under the title instead.
const DROPS = ['seeded', 'seeders', 'age', 'watched', 'state', 'upload']

// The columns that fit `width`. The one it's sorted by always does, or the
// order on screen would be by a value that isn't.
export function columnsFor(width, sortKey) {
  const on = new Set(COLUMNS.map(c => c.key))
  let need = COLUMNS.reduce((s, c) => s + c.width, 0)
  for (const k of DROPS) {
    if (need <= width) break
    if (k === sortKey) continue
    on.delete(k)
    need -= COLUMN[k].width
  }
  return COLUMNS.map(c => c.key).filter(k => on.has(k))
}

// How pruneable a state is: a candidate by its class's priority, then what a
// gate holds back, then what its class protects. Unknown is no place on it.
function stateOrder(g) {
  if (g.pile === 'unknown') return null
  if (g.gate) return Object.keys(GATES).indexOf(g.gate) / 100
  const at = SHOWN_FIRST.indexOf(g.cls) / 100
  return g.pile === 'candidate' ? Math.min(...g.units.map(u => u.level)) + at : at - 1
}

// How much of a title anyone finished: `{share, text, word}`, `share` 0–1 with
// never played below started at all, `word` when the text is one. Null for a
// title whose plays can't be read.
export function watchedOf(g) {
  if (g.playState == null) return null
  if (g.playState === 'never') return { share: 0, text: 'Never', word: true }
  if (g.playState === 'finished') return { share: 1, text: 'Finished', word: true }
  const started = share => Math.max(0.001, Math.min(0.999, share))
  if (g.units.length === 1 && g.units[0].service === 'radarr') {
    const best = g.units[0].c.best
    return isInt(best) ? { share: started(best / 100), text: `${best}%` } : { share: started(0), text: 'Started', word: true }
  }
  const of = g.units.reduce((s, u) => s + (u.c.of || 0), 0)
  const n = g.units.reduce((s, u) => s + Math.min(u.c.finished || 0, u.c.of || 0), 0)
  return { share: started(n / Math.max(1, of)), text: `${n} of ${of}` }
}

// Every group as the ranking has it: the candidates by rank, then the
// protected and the unknown, the biggest first.
export function rankOrder(groups) {
  const rest = pile => groups.filter(g => g.pile === pile).sort((a, b) => (b.freed - a.freed) || (a.id - b.id))
  return [...rankCandidates(groups), ...rest('protected'), ...rest('unknown')]
}

// `ordered` (`rankOrder`'s) by a column. `sort` is `{key, flip}`: a column's own
// first direction unless flipped, and `rank` the ranking as it is. Ties keep the
// ranking's order both ways.
export function sortGroups(ordered, sort) {
  const col = COLUMN[sort?.key]
  if (!col?.value) return ordered
  const dir = (col.first === 'desc' ? -1 : 1) * (sort.flip ? -1 : 1)
  const known = [], unknown = []
  for (const g of ordered) {
    const v = col.value(g)
    if (v == null) unknown.push(g)
    else known.push([v, g])
  }
  known.sort(([a], [b]) => (a < b ? -dir : a > b ? dir : 0))
  return [...known.map(([, g]) => g), ...unknown]
}

// A header's click: its prune-ward way first, then the other. `rank` goes back
// to the ranking, which has only one.
export const nextSort = (sort, key) => (key === 'rank' ? { key, flip: false }
  : { key, flip: sort.key === key ? !sort.flip : false })
export const sortDir = sort => {
  const first = COLUMN[sort.key]?.first
  return !first ? null : (first === 'asc') === !sort.flip ? 'asc' : 'desc'
}

// ── Against the rest of the library (P17, P23) ───────────────────────────────
//
// The four things the score weighs each have a bar under their value: the share
// of the library the title is further out than, the way the ranking reads it
// (bigger, longer unplayed, less uploaded, older), so a longer bar is always
// more reason to prune. It's among every title the page knows, protected ones
// too, and by the value the column shows, so down a sorted column the bars only
// ever go one way. The furthest `FAR_OUT` percent are marked.

export const FAR_OUT = 10
const MIN_POOL = 20      // fewer titles than this, and a share says nothing

const sorted = xs => Float64Array.from(xs.filter(isInt)).sort()
const median = xs => (xs.length ? xs[Math.floor((xs.length - 1) / 2)] : null)

// How many of a sorted list are below `v` (or, `orEqual`, at or below it).
function below(xs, v, orEqual) {
  let a = 0, b = xs.length
  while (a < b) { const m = (a + b) >> 1; if (xs[m] < v || (orEqual && xs[m] === v)) a = m + 1; else b = m }
  return a
}

// Where `v` stands: `share` of the list it's strictly further out than, and
// `top`, "among the furthest N%", the share at least as far out, so titles that
// tie all read the same. Null when there's too little to compare with.
function standing(xs, v, lowest = false) {
  if (xs.length < MIN_POOL || !isInt(v)) return null
  const n = xs.length
  const asFar = lowest ? below(xs, v, true) : n - below(xs, v)
  const past = lowest ? n - below(xs, v, true) : below(xs, v)
  return { share: past / n, top: Math.max(1, Math.ceil(asFar / n * 100)), n }
}

// Each figure over every group, sorted: pass every group, not the filtered ones.
// Upload is over the titles seeding on the trackers picked, or a library mostly
// not seeding would call any upload at all a lot.
export function libraryStats(groups) {
  return {
    n: groups.length,
    size: sorted(groups.map(g => g.measure)),
    idle: sorted(groups.map(g => g.idle)),
    age: sorted(groups.map(g => g.ageDays)),
    upload: sorted(groups.filter(g => g.onPicked && g.yieldKnown).map(g => g.yieldBytes)),
    seeders: sorted(groups.map(g => g.minSeeders)),
    seeded: sorted(groups.map(g => g.seedDays)),
  }
}

// The library's medians, for the table's *Typical title* row, or null when it's
// too small to have one.
export const typicalOf = lib => (lib.n < MIN_POOL ? null
  : Object.fromEntries(['size', 'idle', 'age', 'upload', 'seeders', 'seeded'].map(k => [k, median(lib[k])])))

// The weights the score is made of: with every one Off it goes by size alone.
const weightsInUse = w => (WEIGHT_KEYS.some(k => w[k] > 0) ? w : { size: 1, watch: 0, yield: 0, age: 0 })

// Each column with a bar, and the weight it's for.
export const BARS = { size: 'size', idle: 'watch', upload: 'yield', age: 'age' }

// A group's bar in one column: `{share, top, n, far, off}`, `off` when the
// ranking doesn't weigh it. Null with nothing to draw.
export function barOf(g, lib, key, prefs) {
  const v = COLUMN[key].value(g)
  const s = v == null ? null : standing(lib[key], v, key === 'upload')
  return s && { ...s, far: s.top <= FAR_OUT, off: !(weightsInUse(prefs.weights)[BARS[key]] > 0) }
}

// ── The score, added up (P23) ────────────────────────────────────────────────

// Each factor's part of a candidate's score: `{key, says, weight, points, max}`,
// `says` how strongly it says prune (0–100), and `points` of the `max` its weight
// allows. The points are whole, and add up to the score the row shows: rounded
// one by one they could miss it by two, so the largest remainders round up.
export function scoreParts(g, prefs) {
  if (!g.keep) return null
  const w = weightsInUse(prefs.weights)
  const total = WEIGHT_KEYS.reduce((s, k) => s + (w[k] || 0), 0)
  const whole = (exact, sum) => {
    const out = exact.map(Math.floor)
    const by = exact.map((x, i) => [x - out[i], i]).sort((a, b) => (b[0] - a[0]) || (a[1] - b[1]))
    for (let i = 0, left = sum - out.reduce((s, x) => s + x, 0); i < left; i++) out[by[i % by.length][1]] += 1
    return out
  }
  const max = whole(WEIGHT_KEYS.map(k => 100 * (w[k] || 0) / total), 100)
  const points = whole(WEIGHT_KEYS.map(k => 100 * (w[k] || 0) * (1 - g.keep[k]) / total), scoreOf(g))
  return WEIGHT_KEYS.map((k, i) => ({
    key: k, says: Math.round((1 - g.keep[k]) * 100), weight: prefs.weights[k] || 0, points: points[i], max: max[i],
  }))
}

// The score a row shows, out of 100.
export const scoreOf = g => (g.score == null ? null : Math.round(g.score * 100))

const pickedName = picked => (picked.length === 1 ? picked[0] : 'the trackers picked')

// ── A title in a sentence or two (P17) ───────────────────────────────────────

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

// "<1d", "12d", "5mo", "2y": how long a number of days is, in a table's cell.
export const spanText = days => (!isInt(days) ? null : days < 1 ? '<1d' : agoText(Math.floor(days), 0))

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
