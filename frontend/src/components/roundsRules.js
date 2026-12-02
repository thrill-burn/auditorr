// Rounds' rules: naming and merging the record, the since-last-visit marker,
// pins, and what "Closest to unlocking" lists. No React, so
// backend_tests/test_rounds_rules.py runs it under node, against a payload the
// real `rounds.build_state` wrote. Rounds.jsx only draws what these return.

export const PIN_MAX = 5          // PlayStation's number, per game; here per browser
export const CLOSEST_N = 3        // "Closest to unlocking" with nothing pinned
export const RECENT_N = 5         // "Recently earned"
export const PINS_KEY = 'auditorr_rounds_pins'
export const SEEN_KEY = 'auditorr_rounds_seen'

// A rung threshold is frozen at its number, and every ladder's rung 1 fires on
// a new install's first audit, so without this the record opens on a screenful
// of "1 audits completed". Only ever touches the first word of a bare "1",
// which is why `terms` is written noun-first (LADDER_FACET), and leaves -ss
// alone so "1 spotless" survives.
export function singularise(value, phrase) {
  if (value !== '1' || !phrase) return phrase
  const [head, ...rest] = phrase.split(' ')
  const one = /(x|s|z|ch|sh)es$/.test(head) ? head.slice(0, -2)
    : /ss$/.test(head) ? head
      : head.replace(/s$/, '')
  return [one, ...rest].join(' ')
}

// History stamps are the server's own naive ISO strings, so they compare as
// strings. A run's `ran_at` may be spelled with a space where `isoformat()`
// writes a T, which would sort a same-day pair wrongly; one spelling fixes it.
const stamp = at => String(at || '').replace(' ', 'T')
export const dayOf = at => stamp(at).slice(0, 10)

// Every entry named from the ladders and feats already in the payload, newest
// first as the server ships it. Nothing here is stored twice or frozen at earn
// time, so a renamed rung reads correctly in the history.
export function nameHistory(history, ladders, feats) {
  const byLadder = Object.fromEntries((ladders || []).map(l => [l.id, l]))
  const byFeat = Object.fromEntries((feats || []).map(f => [f.id, f]))
  return (history || []).map((e, i) => {
    const base = { at: e.at, day: dayOf(e.at) }
    if (e.kind === 'prior') {
      return { ...base, key: `p${i}`, kind: 'prior', icon: 'trophy',
        rungs: e.rungs || 0, feats: e.feats || 0, points: null }
    }
    if (e.kind === 'feat') {
      const f = byFeat[e.id]
      const r = f && f.rung
      const l = r && byLadder[r.ladder]
      return { ...base, key: `f${i}-${e.id}`, kind: 'feat', id: e.id,
        icon: l ? l.id : 'trophy',
        label: f ? f.label : e.id, desc: f ? f.desc : '',
        points: f ? f.points : null,
        rung: r ? { ladder: r.ladder, n: r.n, name: l ? l.name : r.ladder, of: l ? l.tiers_total : null } : null }
    }
    const l = byLadder[e.id]
    const t = l && (l.tiers || [])[e.n - 1]
    return { ...base, key: `r${i}-${e.id}-${e.n}`, kind: 'rung', id: e.id, n: e.n, icon: e.id,
      ladder: l ? l.name : null, of: l ? l.tiers_total : null,
      label: t ? t.label : e.id,
      // What the rung took: its threshold and the ladder's `terms`.
      detail: t ? [t.at_label, singularise(t.at_label, l.terms || l.measures)].filter(Boolean).join(' ') : '',
      points: t ? t.points : null,
      milestone: null }
  })
}

// One accomplishment, one row (2026-11-28). A milestone feat (`rung` set, the
// server's FEAT_RUNG) that landed the same day as its rung rides the rung's
// row, its points added in, so the running total is unchanged. They share a
// stamp when one audit crossed both, which is the usual case; a day is the
// looser match the record's own date gutter already uses. A milestone whose
// rung landed another day (a peak latched before the feat existed) keeps a row
// of its own.
export function mergeMilestones(entries) {
  const out = (entries || []).map(e => (e.kind === 'rung' ? { ...e, milestone: null } : e))
  const hosts = new Map()
  for (const e of out) if (e.kind === 'rung') hosts.set(`${e.id}:${e.n}:${e.day}`, e)
  return out.filter(e => {
    if (e.kind !== 'feat' || !e.rung) return true
    const host = hosts.get(`${e.rung.ladder}:${e.rung.n}:${e.day}`)
    if (!host || host.milestone) return true
    // Some feats were named after the rung they repeat ("A Small Circle");
    // `same` lets the row skip saying the name twice.
    host.milestone = { label: e.label, points: e.points, same: e.label === host.label }
    if (e.points != null) host.points = (host.points || 0) + e.points
    return false
  })
}

// Walked backwards from the rank readout, never forwards from zero: the rank
// also carries the setup steps and whatever the `prior` marker covers, so a
// forward sum would disagree with the number at the top of the page.
export function withRunningTotals(entries, points) {
  let running = points || 0
  return (entries || []).map(e => {
    const total = Math.max(0, running)
    running -= e.points || 0
    return { ...e, total }
  })
}

// The record as the page draws it.
export function recordEntries(data) {
  const { history, ladders, feats, rank } = data || {}
  return withRunningTotals(mergeMilestones(nameHistory(history, ladders, feats)), rank && rank.points)
}

// ── Since your last visit ────────────────────────────────────────────────────
//
// The newest stamp this browser has seen, and the day it saw it. Per browser,
// like the map's switches: it's a convenience, not a record. Written whenever
// the page loads data, unlike the stored prefs elsewhere, which are written
// only when changed: a last-seen marker is the one value whose job is to move
// on every visit.
export function readSeen(storage) {
  try {
    const v = JSON.parse(storage.getItem(SEEN_KEY))
    return v && typeof v.at === 'string' ? v : null
  } catch { return null }
}

export function writeSeen(storage, history, now = new Date()) {
  const at = newestAt(history)
  if (!at) return
  try { storage.setItem(SEEN_KEY, JSON.stringify({ at, on: now.toISOString() })) } catch { /* private window */ }
}

export function newestAt(history) {
  let best = null
  for (const e of history || []) {
    if (e.kind === 'prior' || !e.at) continue
    if (best === null || stamp(e.at) > stamp(best)) best = e.at
  }
  return best
}

// Entries newer than what this browser last saw. Nothing on a first visit:
// with no marker every entry would be "new", which says nothing.
export function newSince(entries, seen) {
  if (!seen || !seen.at) return []
  const mark = stamp(seen.at)
  return (entries || []).filter(e => e.kind !== 'prior' && stamp(e.at) > mark)
}

export function sinceSummary(fresh) {
  const rungs = fresh.filter(e => e.kind === 'rung').length
  const feats = fresh.filter(e => e.kind === 'feat').length
  const points = fresh.reduce((s, e) => s + (e.points || 0), 0)
  return { rungs, feats, points }
}

// ── Dates on the shelf ───────────────────────────────────────────────────────
//
// When each rung and feat landed, read off the record. What the `prior` marker
// covers has no date and never gets one; it reads "before" the marker's day.
export function earnedDates(history) {
  const rung = {}, feat = {}
  let prior = null
  for (const e of history || []) {
    if (e.kind === 'prior') {
      if (!prior || stamp(e.at) < stamp(prior)) prior = e.at
    } else if (e.kind === 'feat') {
      if (!feat[e.id]) feat[e.id] = e.at
    } else if (!rung[`${e.id}:${e.n}`]) {
      rung[`${e.id}:${e.n}`] = e.at
    }
  }
  return { rung, feat, prior }
}

// `{at}` for a dated item, `{before}` for one the marker covers, null for
// anything not earned.
export function dateFor(dates, kind, key, earned) {
  if (!earned || !dates) return null
  const at = (kind === 'feat' ? dates.feat : dates.rung)[key]
  if (at) return { at }
  return dates.prior ? { before: dates.prior } : null
}

// ── Pins ─────────────────────────────────────────────────────────────────────
//
// Up to five ladders or feats, in the order pinned, leading "Closest to
// unlocking". Per browser, written only when one is pinned or unpinned.
export const pinKey = (kind, id) => `${kind}:${id}`

export function readPins(storage) {
  try {
    const v = JSON.parse(storage.getItem(PINS_KEY))
    return Array.isArray(v) ? v.filter(k => typeof k === 'string').slice(0, PIN_MAX) : []
  } catch { return [] }
}

export function writePins(storage, pins) {
  try { storage.setItem(PINS_KEY, JSON.stringify(pins)) } catch { /* private window */ }
}

// A full list refuses a sixth rather than dropping the oldest: a pin that
// disappears by itself is worse than a button that says why it can't.
export function togglePin(pins, key) {
  if (pins.includes(key)) return pins.filter(k => k !== key)
  return pins.length >= PIN_MAX ? pins : [...pins, key]
}

// Something left to chase and somewhere to show it: a maxed ladder has no next
// rung, an earned feat nothing to wait for, a milestone is its rung's, and a
// hidden feat isn't on the page.
export const pinnableLadder = l => !!l && !l.maxed
export const pinnableFeat = f => !!f && !f.earned && !f.rung && !f.hidden

function ladderRow(l, pinned) {
  return { key: pinKey('ladder', l.id), kind: 'ladder', id: l.id, icon: l.id, pinned,
    label: l.next_label, ladder: l.name, n: l.next_n, of: l.tiers_total,
    pct: l.pct, readout: `${l.value_label} / ${l.next_at_label}` }
}

function featRow(f, pinned) {
  const p = f.progress
  return { key: pinKey('feat', f.id), kind: 'feat', id: f.id, icon: 'trophy', pinned,
    label: f.label, desc: f.desc,
    pct: p ? p.pct : null, readout: p ? `${p.value_label} / ${p.target_label}` : '' }
}

// Pinned first, in pin order; then the ladders nearest their next rung, to
// three rows in all. Three pins or more and the list is yours alone, which is
// how a ladder that can't move (High Water, waiting on a scan that uses more
// memory) comes off it. A pin that no longer resolves (maxed, earned, renamed
// away) is skipped, not shown as a hole.
export function closestRows(ladders, feats, pins, n = CLOSEST_N) {
  const byLadder = Object.fromEntries((ladders || []).map(l => [l.id, l]))
  const byFeat = Object.fromEntries((feats || []).map(f => [f.id, f]))
  const pinned = []
  for (const key of pins || []) {
    const [kind, id] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)]
    if (kind === 'ladder' && pinnableLadder(byLadder[id])) pinned.push(ladderRow(byLadder[id], true))
    else if (kind === 'feat' && pinnableFeat(byFeat[id])) pinned.push(featRow(byFeat[id], true))
  }
  const taken = new Set(pinned.map(r => r.key))
  const auto = (ladders || [])
    .filter(l => !l.maxed && !taken.has(pinKey('ladder', l.id)))
    .sort((a, b) => b.pct - a.pct)
    .slice(0, Math.max(0, n - pinned.length))
    .map(l => ladderRow(l, false))
  return [...pinned, ...auto]
}

// ── The feats grid ───────────────────────────────────────────────────────────
//
// A milestone is shown on its rung, and a hidden feat only once earned.
export const shownFeat = f => !f.rung && (!f.hidden || f.earned)
