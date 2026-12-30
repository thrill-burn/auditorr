"""Prune's page rules (`frontend/src/components/workflows/pruneRules.js`), under node.

The page classifies each unit's watch history, gates each group, and ranks the
candidates (PRUNE §4, P8). All of it is pure, so it's held here against a
payload holding one unit of each class. A machine without node skips; CI
without it fails, as the Rounds and library map rules do.
"""

import json
import os
import shutil
import subprocess
import unittest
from datetime import date
from pathlib import Path

import prune

RULES = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                     'frontend', 'src', 'components', 'workflows', 'pruneRules.js')
GB = 1024 ** 3
TODAY = (date(2026, 12, 13) - date(1970, 1, 1)).days
DAY = 86400


def _day(d):
    return (d - date(1970, 1, 1)).days


def movie(arr_id, plays=(), added_days_ago=500, in_plex=True, kept=None, bytes_=10 * GB,
          held=0, copies=0):
    return {'service': 'radarr', 'connection_id': 'radarr', 'arr_id': arr_id, 'season': None,
            'title': f'Film {arr_id}', 'year': 2000 + arr_id, 'bytes': bytes_, 'files': 1,
            'held': held, 'seeded': 0, 'copies': copies,
            'added': (TODAY - added_days_ago) * DAY if added_days_ago is not None else None,
            'in_plex': in_plex, 'kept': kept, 'plays': [list(p) for p in plays]}


def season(series, n, plays=(), files=3, added_days_ago=500, bytes_=5 * GB):
    return {'service': 'sonarr', 'connection_id': 'sonarr', 'arr_id': series, 'season': n,
            'title': f'Show {series}', 'year': 2010, 'bytes': bytes_, 'files': files, 'held': 0,
            'seeded': 0, 'copies': 0, 'added': (TODAY - added_days_ago) * DAY, 'in_plex': True,
            'kept': None, 'plays': [list(p) for p in plays]}


def reg(tracker='a.example', up90=0, seeding_days=400, seeders=10, **kw):
    return {'tracker': tracker, 'state': 'uploading', 'uploaded': up90,
            'seeding_time': seeding_days * DAY, 'added_on': 1, 'last_activity': 1,
            'seeders': seeders, 'up': [0, 0, up90, up90, up90], **kw}


UNITS = [
    movie(0, in_plex=False),                                               # 0 unknown
    movie(1, kept='label'),                                                # 1 kept
    movie(2, plays=[(_day(date(2023, 12, 20)), 100, None),
                    (_day(date(2024, 12, 24)), 95, None)]),                # 2 seasonal
    movie(3, plays=[(TODAY - 100, 100, None), (TODAY - 20, 100, None)]),   # 3 regular
    movie(4, plays=[(TODAY - 5, 40, None)]),                               # 4 in progress
    movie(5, plays=[(TODAY - 30, 100, None)]),                             # 5 recent
    season(7, 2),                                                          # 6 up next
    season(7, 1, plays=[(TODAY - 3, 100, 1)]),                             # 7 in progress
    movie(8, added_days_ago=10),                                           # 8 new
    movie(9, plays=[(TODAY - 400, 100, None)], bytes_=40 * GB),            # 9 done
    movie(10, plays=[(TODAY - 200, 30, None)], bytes_=8 * GB),             # 10 abandoned
    movie(11, added_days_ago=900, bytes_=20 * GB),                         # 11 shelf
    movie(12, added_days_ago=900),                                         # 12 shelf, H&R
    movie(13, added_days_ago=900),                                         # 13 shelf, last seeder
    season(14, 1, plays=[(TODAY - 500, 100, e) for e in (1, 2, 3)]),       # 14 done
    season(14, 2, added_days_ago=700),                                     # 15 shelf
    season(16, 1, plays=[(TODAY - 500, 100, e) for e in (1, 2, 3)]),       # 16 done
    season(16, 2, plays=[(TODAY - 2, 50, 1)]),                             # 17 in progress
    movie(18, added_days_ago=None),                                        # 18 age unknown
    movie(19, added_days_ago=900, bytes_=30 * GB, held=10 * GB, copies=2), # 19 shelf, held
]
GROUPS = [
    {'units': [0], 'extra': 0, 'regs': []},
    {'units': [1], 'extra': 0, 'regs': []},
    {'units': [2], 'extra': 0, 'regs': []},
    {'units': [3], 'extra': 0, 'regs': []},
    {'units': [4], 'extra': 0, 'regs': []},
    {'units': [5], 'extra': 0, 'regs': []},
    {'units': [6, 7], 'extra': 0, 'regs': []},
    {'units': [8], 'extra': 0, 'regs': []},
    {'units': [9], 'extra': 2 * GB, 'regs': [reg(up90=60 * GB), reg('u.example', up90=500 * GB)]},
    {'units': [10], 'extra': 0, 'regs': [reg(up90=0)]},
    {'units': [11], 'extra': 0, 'regs': [reg(up90=0), {'tracker': 'a.example', 'gone': True}]},
    {'units': [12], 'extra': 0, 'regs': [reg('h.example', seeding_days=5)]},
    {'units': [13], 'extra': 0, 'regs': [reg(seeders=1)]},
    {'units': [14, 15], 'extra': 0, 'regs': [reg(up90=0)]},
    {'units': [16, 17], 'extra': 0, 'regs': []},
    {'units': [18], 'extra': 0, 'regs': []},
    {'units': [19], 'extra': 0, 'regs': []},
]
# Seasonal needs the same thing finished again a year or more later, near the
# same time of year, and lapses after two years with no return.
SEASON_CASES = [
    # A season binged across New Year: two episodes, six days apart.
    season(30, 1, plays=[(_day(date(2025, 12, 28)), 100, 1), (_day(date(2026, 1, 3)), 100, 2)]),
    # A season watched once, an episode a month for a year.
    season(31, 1, files=12, plays=[(_day(date(2025, 1, 10)) + 30 * i, 100, i + 1) for i in range(12)]),
    # A Christmas episode, watched again the next December.
    season(32, 1, plays=[(_day(date(2024, 12, 20)), 100, 5), (_day(date(2025, 12, 22)), 100, 5)]),
    # A film two Christmases apart.
    movie(33, plays=[(_day(date(2023, 12, 20)), 100, None), (_day(date(2025, 12, 21)), 100, None)]),
    # A Christmas film last watched three Christmases ago.
    movie(34, plays=[(_day(date(2021, 12, 24)), 100, None), (_day(date(2022, 12, 24)), 100, None),
                     (_day(date(2023, 12, 20)), 100, None)]),
    # A season's plays with no episode number can't say what came back.
    season(35, 1, plays=[(_day(date(2024, 12, 20)), 100, None), (_day(date(2025, 12, 22)), 100, None)]),
]
# P16 amendment 1: a season watched through once is one watch, however long it
# took. Eight episodes: the pilot 98 days ago, the rest a month later.
_ONE_PASS = [(TODAY - 98, 100, 1), (TODAY - 68, 100, 2)] + [(TODAY - 63 + i, 100, e) for i, e in enumerate(range(3, 9))]
REGULAR_CASES = [
    season(40, 1, files=8, plays=_ONE_PASS),
    # The same, with episode 3 finished again 40 days after the first time.
    season(41, 1, files=8, plays=_ONE_PASS + [(TODAY - 23, 100, 3)]),
    # Stopped at 87% overnight and finished the next day: a resume, not a rewatch.
    season(42, 1, files=8, plays=_ONE_PASS + [(TODAY - 60, 87, 7)]),
    # Seven of eight finished: a slow watch or a sitcom rewatched at random, no telling.
    season(43, 1, files=8, plays=[p for p in _ONE_PASS if p[2] != 8]),
    # No episode numbers: nothing says each was finished once.
    season(44, 1, files=8, plays=[(d, pct, None) for d, pct, _ in _ONE_PASS]),
    # Episode 3 again 20 days after the first time: under the 30-day gap a
    # repeat too soon to count, over 14 days one that does.
    season(45, 1, files=8, plays=_ONE_PASS + [(TODAY - 43, 100, 3)]),
    # Every episode once, and weeks later a play that doesn't say which one.
    season(46, 1, files=8, plays=_ONE_PASS + [(TODAY - 20, 100, None)]),
]
# P18: what an ignore entry covers, asked of both languages: the page leaves a
# title off its list by one, and a delete refuses it by the other.
_MOVIE, _S1, _S2 = ['r', 'radarr', 1, None], ['s', 'sonarr', 4, 1], ['s', 'sonarr', 4, 2]
_SHOW, _SPECIALS = ['s', 'sonarr', 4, None], ['s', 'sonarr', 4, 0]
IGNORE_UNITS = [_MOVIE, _S1, _S2, _SHOW, _SPECIALS, ['s', 'sonarr', 5, 1], ['s4k', 'sonarr', 4, 1],
                ['r', 'radarr', 4, None], ['s', 'radarr', 4, None]]
IGNORE_CASES = [(e, u) for e in IGNORE_UNITS for u in IGNORE_UNITS]
PAYLOAD = {
    'today': TODAY, 'units': UNITS, 'groups': GROUPS, 'ignore_cases': IGNORE_CASES,
    'torrents': {'ok': True},
    'uploads': {'first_day': '2026-11-01', 'windows': [7, 30, 90, 180, 365]},
    'trackers': ['a.example', 'h.example', 'u.example'],
    'tracker_rules': {'h.example': {'min_seed_days': 14}},
    'season_cases': SEASON_CASES,
    'regular_cases': REGULAR_CASES,
}

SCRIPT = r"""
const R = await import(process.argv[1])
let s = ''
for await (const c of process.stdin) s += c
const { payload } = JSON.parse(s)
const prefs = R.normalizePrefs(null)
const groups = R.buildGroups(payload, prefs)
const ctx = { today: payload.today, prefs, recentSeasons: new Map([['sonarr|7', [1]]]) }
const strip = g => ({ id: g.id, pile: g.pile, cls: g.cls, title: g.title, sub: g.sub, freed: g.freed,
  reasons: g.reasons, gate: g.gate, yieldBytes: g.yieldBytes, yieldKnown: g.yieldKnown,
  yieldSince: g.yieldSince, score: g.score, ageDays: g.ageDays, outside: g.outside,
  onPicked: g.onPicked, gone: g.gone, live: g.live, copies: g.copies, held: g.held })
const rank = ps => R.rankCandidates(R.buildGroups(payload, ps)).map(g => g.id)
const offline = R.buildGroups({ ...payload, torrents: { ok: false } }, prefs)
// The upload filter: a.example picked (and one the payload no longer lists).
const pickA = { trackers: ['a.example', 'gone.example'], show: 'all' }
const groupsA = R.buildGroups(payload, prefs, pickA)
// The client didn't answer: every registration is unknown, as the server sends it.
const unasked = { ...payload, torrents: { ok: false },
  groups: payload.groups.map(g => ({ ...g, regs: g.regs.map(r => ({ tracker: r.tracker, unknown: true })) })) }
const sstore = { v: null, getItem() { return this.v }, setItem(k, v) { this.v = v } }
R.writeFilter(sstore, { trackers: ['u.example'], show: 'none' })
// The server estimated what came before the first point (P14): only
// u.example's figure on title 8 is partly an estimate, in the longer windows.
const estPayload = { ...payload, uploads: { ...payload.uploads, estimated: true },
  groups: payload.groups.map((g, i) => (i !== 8 ? g : { ...g, regs: g.regs.map(r => ({
    ...r, est: r.tracker === 'u.example' ? [false, false, true, true, true] : [false, false, false, false, false] })) })) }
const estAll = R.buildGroups(estPayload, prefs)
const estA = R.buildGroups(estPayload, prefs, pickA)
// A show watched all year for five years: 1,825 completed plays.
const busy = { ...payload.units[3], plays: Array.from({ length: 1825 }, (_, i) => [payload.today - i, 100, null]) }
const t0 = Date.now()
const busyCls = R.classifyUnit(busy, ctx)
const busyMs = Date.now() - t0
const thrower = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
const store = { v: null, getItem() { return this.v }, setItem(k, v) { this.v = v } }
R.writePrefs(store, R.withWeight(prefs, 'yield', 0))
// P16: each class's prune priority. Watch history alone, so only it ranks.
const shelfNever = R.withClassLevel(prefs, 'shelf', 'never')
const watchOnly = ['size', 'yield', 'age'].reduce((p, k) => R.withWeight(p, k, 0), prefs)
const doneFirst = R.withClassLevel(R.withClassLevel(watchOnly, 'done', 'high'), 'abandoned', 'low')
const p16 = {
  shelfNever: R.buildGroups(payload, shelfNever).map(g => [g.id, g.pile, g.cls]),
  recentHigh: R.buildGroups(payload, R.withClassLevel(prefs, 'recent', 'high')).map(g => [g.id, g.pile, g.cls]),
  rankWatch: rank(watchOnly),
  rankDoneFirst: rank(doneFirst),
  refused: [R.withClassLevel(prefs, 'kept', 'high') === prefs, R.withClassLevel(prefs, 'done', 'soon') === prefs,
            R.pileOf({ classes: { kept: 'high', unknown: 'high' } }, 'kept'),
            R.pileOf({ classes: { kept: 'high', unknown: 'high' } }, 'unknown')],
  finished30: R.classifyUnit(payload.units[10], { ...ctx, prefs: { ...prefs, finishedPct: 30 } }),
  tally: R.classTally(groups),
  defaults: [R.classesAtDefaults(prefs), R.classesAtDefaults(shelfNever),
             R.classesAtDefaults({ ...prefs, newDays: 9 }),
             R.classesAtDefaults(R.withClassDefaults({ ...shelfNever, newDays: 9 })),
             R.withClassDefaults({ ...watchOnly, newDays: 9 }).weights],
  // [class, days since the last play] -> how strongly it says prune, out of 100.
  says: [['abandoned', 0], ['abandoned', 122], ['abandoned', 730], ['abandoned', 2000], ['shelf', 0], ['shelf', 365], ['shelf', 730], ['recent', 730]]
    .map(([cls, d]) => Math.round(100 * (1 - R.watchKeep({ c: { cls, last: 5000 - d } }, 5000, prefs)))),
  levels: R.LEVELS,
  stored: (c => ({ shelf: c.shelf, done: c.done, recent: c.recent }))(
    R.normalizePrefs({ version: 2, preset: 'watched', classes: { shelf: 'normal', done: 'high', recent: 'normal' } }).classes),
  weightScale: [R.WEIGHTS, Object.values(R.PRESETS).flatMap(p => Object.values(p.weights)).filter(w => !R.WEIGHTS.includes(w)),
                R.withWeight(R.normalizePrefs(null), 'age', 2).weights.age, R.withWeight(R.normalizePrefs(null), 'age', 3).weights.age],
  norm: R.normalizePrefs({ version: 1, preset: 'watched', finishedPct: 120,
                           classes: { shelf: 'never', done: 'bogus', kept: 'high', unknown: 'high' } }),
  normOld: R.normalizePrefs({ version: 1, preset: 'space', newDays: 30 }),
}
// P18, P19: titles ignored, deleted since the scan, and what a selection holds.
const p18 = (() => {
  const unit = i => R.unitId(payload.units[i])
  const ignored = [{ id: 'film', at: '2026-12-01', units: [unit(9)], title: 'Film 9', sub: '2009' },
                   { id: 'show', at: '2026-12-02', units: [['sonarr', 'sonarr', 14, null]], title: 'Show 14', sub: 'Whole show' },
                   { id: 'left', at: '2026-12-03', units: [['radarr', 'radarr', 999, null]], title: 'Gone Film', sub: '' }]
  const all = R.buildGroups({ ...payload, ignored, gone: [unit(10), unit(16)] }, prefs)
  const pile = (gs, id) => gs.find(g => g.id === id)?.pile ?? null
  const rows = R.ignoredRows(ignored, all)
  const keys = R.buildGroups({ ...payload, units: [...payload.units].reverse(),
    groups: payload.groups.map(g => ({ ...g, units: g.units.map(i => payload.units.length - 1 - i) })) }, prefs).map(g => g.key)
  // Seasons 1 and 2 of two shows, a protected title, an unknown one, an ignored
  // entry and a deleted one, with a key no row on screen has.
  const listed = all.filter(g => g.pile !== 'ignored')
  const sel = new Set([listed.find(g => g.id === 10).key, listed.find(g => g.id === 1).key, listed.find(g => g.id === 0).key,
    listed.find(g => g.id === 6).key, 'g:[\"nowhere\"]', 'i:film', 'd:old'])
  const got = R.selectionOf(sel, listed.filter(g => g.id !== 1), rows, [{ id: 'old' }, { id: 'other' }])
  return {
    piles: [pile(all, 8), pile(all, 13), pile(all, 9), pile(all, 14), pile(all, 10)],
    rows: rows.map(r => [r.id, r.titles, r.freed / 1024 ** 3]),
    tally: [R.classTally(groups).classes.done.n, R.classTally(all).classes.done.n],
    sameKeys: JSON.stringify(keys) === JSON.stringify(groups.map(g => g.key)), unique: new Set(keys).size === keys.length,
    entries: R.ignoreEntries([groups.find(g => g.id === 13), groups.find(g => g.id === 8)]),
    merged: R.ignoreEntries([{ title: 'One', sub: '', others: ['Two', 'Three'], unitIds: [unit(1), unit(2)] }]),
    shows: R.showEntries([groups.find(g => g.id === 13), groups.find(g => g.id === 6), groups.find(g => g.id === 8)]),
    sel: { titles: got.titles.map(g => g.id), doomed: got.doomed.map(g => g.id), byHand: got.byHand.map(g => g.id), blocked: got.blocked,
      freed: got.freed / 1024 ** 3, shows: got.shows.map(s => s.title), ignored: got.ignored.map(e => e.id), pruned: got.pruned.map(r => r.id) },
    covers: payload.ignore_cases.map(([e, u]) => !!R.ignoredBy([{ units: [e] }], [u])),
    pack: [R.ignoredBy(ignored, [unit(3), unit(9)])?.id, R.ignoredBy(ignored, [unit(3)]), R.ignoredBy(undefined, [unit(3)])],
  }
})()
// P21: Leaving Soon. Stored: the first ranked title, one that has left the
// library, and the third ranked, which Plex couldn't find.
const p21 = (() => {
  const ranked = R.rankCandidates(groups)
  const unit = i => R.unitId(payload.units[i])
  const state = { titles: [
    { units: ranked[0].unitIds, title: 'a', sub: '', since: '2026-12-01T10:00:00', found: true },
    { units: [['radarr', 'radarr', 999, null]], title: 'b', sub: '', since: '2026-12-02T10:00:00', found: true },
    { units: ranked[2].unitIds, title: 'c', sub: '', since: '2026-12-03T10:00:00', found: false },
  ] }
  const since = R.leavingSince(state)
  return {
    ranked: ranked.map(g => [g.id, g.unitIds, g.title, g.sub]),
    titles: R.leavingTitles(ranked, 2),
    all: R.leavingTitles(ranked, 100).length,
    diff2: R.leavingDiff(state, ranked, 2, groups),
    diff3: R.leavingDiff(state, ranked, 3, groups),
    none: R.leavingDiff(null, ranked, 2, groups),
    since: groups.map(g => [g.id, R.groupLeaving(g, since)]),
    earliest: R.leavingSince({ titles: [{ units: [unit(9)], since: '2026-12-05' }, { units: [unit(9)], since: '2026-12-01' }] })
      .get(JSON.stringify(unit(9))),
    sizes: [R.LEAVING_SIZES, R.LEAVING_SIZE],
    // The page opens on Watched (P23): version 2 opened on Custom.
    prefs: [R.normalizePrefs(null),
            R.normalizePrefs({ version: 1, preset: 'watched', weights: { size: 1, watch: 3, yield: 1, age: 1 }, window: 30, classes: { shelf: 'never' } }),
            R.normalizePrefs({ version: 1, preset: 'space', window: 30 }),
            R.normalizePrefs({ version: 1, preset: 'seed' }),
            R.normalizePrefs({ version: 2, preset: 'watched' }),
            R.normalizePrefs({ version: 2, preset: 'custom', weights: { size: 1, watch: 3, yield: 1, age: 1 }, window: 30, classes: { shelf: 'never' } }),
            R.normalizePrefs({ version: 2, preset: 'custom', weights: { size: 2, watch: 3, yield: 1, age: 1 } }),
            R.normalizePrefs({ version: 3, preset: 'custom', weights: { size: 1, watch: 3, yield: 1, age: 1 } }),
            R.normalizePrefs({ version: 4, preset: 'space' })],
  }
})()
console.log(JSON.stringify({
  p21,
  p18,
  p16,
  classes: payload.units.map(u => R.classifyUnit(u, ctx)),
  groups: groups.map(strip),
  ranked: R.rankCandidates(groups).map(g => g.id),
  rankSpace: rank(R.withPreset(prefs, 'space')),
  rankSeed: rank(R.withPreset(prefs, 'seed')),
  rankSize: rank(['watch', 'yield', 'age'].reduce((p, k) => R.withWeight(p, k, 0), R.withWeight(prefs, 'size', 3))),
  offline: offline.map(g => [g.id, g.pile, g.reasons.map(r => r.kind), g.gate]),
  picked: R.pickedTrackers(payload, pickA),
  groupsA: groupsA.map(strip),
  rankSeedA: R.rankCandidates(R.buildGroups(payload, R.withPreset(prefs, 'seed'), pickA)).map(g => g.id),
  none: R.filterGroups(groupsA, { show: 'none' }).map(g => g.id),
  some: R.filterGroups(groupsA, { show: 'some' }).map(g => g.id),
  all: R.filterGroups(groupsA, { show: 'all' }).length,
  noneUnasked: R.filterGroups(R.buildGroups(unasked, prefs), { show: 'none' }).map(g => g.id),
  someUnasked: R.filterGroups(R.buildGroups(unasked, prefs), { show: 'some' }).map(g => g.id),
  filters: [R.normalizeFilter(null), R.normalizeFilter({ trackers: ['a', 'a', 3, ''], show: 'bogus' }),
            R.readFilter(thrower), R.readFilter(sstore),
            R.pickedTrackers(payload, { trackers: ['gone.example'] })],
  // P17: the filters, and the sentence of a row.
  p17: (() => {
    const bytes = b => `${Math.round(b / 1024 ** 3 * 10) / 10} GB`
    const all = { plays: 'never', idle: 12, trackers: ['a.example'], show: 'none', size: { min: '5', max: '', unit: 'GB' } }
    const ids = f => R.filterGroups(groups, f).map(g => g.id)
    // Forty titles: size i GB, last played 10·i days ago, added that and 100
    // more, uploading less the bigger they are. Ids 0–39, so 39 is the furthest out.
    const today = payload.today, GB = 1024 ** 3
    const lib = { today, trackers: ['a.example', 'b.example'], torrents: { ok: true }, uploads: { estimated: true, first_day: '2026-12-01' },
      units: Array.from({ length: 40 }, (_, i) => ({ service: 'radarr', connection_id: 'r', arr_id: i, title: `F${i}`, bytes: (i + 1) * GB,
        files: 1, held: 0, copies: 0, in_plex: true, kept: null, added: (today - 10 * i - 300) * 86400, plays: [[today - 10 * i - 200, 100, null]] })),
      groups: Array.from({ length: 40 }, (_, i) => ({ units: [i], extra: 0, regs: i === 38 ? [] : [{ tracker: 'a.example', state: i === 37 ? 'stoppedUP' : 'stalledUP',
        seeding_time: 400 * 86400, seeders: 12, added_on: 1, up: [0, 0, (39 - i) * GB, 0, 0], est: [false, false, true, false, false] }] })) }
    const at = (p, filter) => {
      const gs = R.buildGroups(lib, p, filter), st = R.libraryStats(gs), pk = R.pickedTrackers(lib, filter)
      return { say: i => R.summaryText(gs[i], p, today, pk, bytes), typical: R.typicalOf(st), gs, st,
        bars: i => Object.keys(R.BARS).map(k => { const b = R.barOf(gs[i], st, k, p); return [k, b && Math.round(b.share * 1000) / 10, b?.top, b?.far, b?.off] }) }
    }
    const w = at(prefs), seed = at(R.withPreset(prefs, 'seed'))
    const other = at(R.withPreset(prefs, 'seed'), { trackers: ['b.example', 'gone'] })
    const small = R.libraryStats(groups)
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
    // Every column, both ways: bars down it, in the order it sorts by.
    const everyWay = R.COLUMNS.filter(c => c.value).flatMap(c => [false, true].map(flip => ({ key: c.key, flip })))
    const monotone = everyWay.filter(x => R.BARS[x.key]).map(x => {
      const shares = R.sortGroups(R.rankOrder(w.gs), x).map(g => R.barOf(g, w.st, x.key, prefs)?.share)
      return [x.key, x.flip, shares.every((v, i) => !i || (x.flip ? shares[i - 1] <= v : shares[i - 1] >= v)), new Set(shares).size > 10]
    })
    const ordered = R.rankOrder(groups)
    const series = u => ({ service: 'sonarr', files: 8, of: 8, season: 2, added: (today - 400) * 86400, ...u })
    const gsay = (units, g) => R.summaryText({ units, cls: units[0].c.cls, lastPlay: units[0].c.last, ageDays: 400,
      regs: [], seedingKnown: true, live: 0, onPicked: false, ...g }, prefs, today, [], bytes)
    return {
      labels: Object.fromEntries(Object.entries(R.PRESETS).map(([k, p]) => [k, p.label])),
      // Every filter holds in every ranking.
      everyRanking: ['watched', 'seed', 'space', 'custom'].map(p => {
        const ps = { ...R.withPreset(prefs, p), window: 30, sizeBy: 'file' }
        const gs = R.buildGroups(payload, ps)
        return [R.filterGroups(gs, all).map(g => g.id), R.filterGroups(gs, { ...all, show: 'not' }).map(g => g.id), gs[13].measure / GB, gs[8].yieldSpan]
      }),
      never: ids({ plays: 'never' }), started: ids({ plays: 'started' }), finished: ids({ plays: 'finished' }),
      idle12: ids({ idle: 12 }), idle24: ids({ idle: 24 }), not: ids({ show: 'not' }), over25: ids({ size: { min: '25', max: '', unit: 'GB' } }),
      notUnasked: R.filterGroups(R.buildGroups(unasked, prefs), { show: 'not' }).map(g => g.id),
      filtered: [R.isFiltered({ trackers: ['a.example'] }), R.isFiltered({ idle: 3 }), R.isFiltered({ size: { min: 'x', max: '' } }),
                 R.withoutFilters(all)],
      bars: { top: w.bars(39), mid: w.bars(20), stopped: w.bars(37), none: w.bars(38), seed: seed.bars(39) },
      allOff: R.barOf(w.gs[39], w.st, 'size', ['size', 'watch', 'yield', 'age'].reduce((p, k) => R.withWeight(p, k, 0), prefs)).off,
      small: [R.barOf(groups[8], small, 'size', prefs), R.typicalOf(small)],
      monotone,
      sorts: Object.fromEntries(everyWay.map(x => [`${x.key}${x.flip ? '-' : ''}`, R.sortGroups(ordered, x).map(g => g.id)])),
      nulls: Object.fromEntries(R.COLUMNS.filter(c => c.value).map(c => [c.key, groups.filter(g => c.value(g) == null).map(g => g.id)])),
      ordered: ordered.map(g => [g.id, g.pile]),
      // A sort and a search are asked of the same groups, and change nothing on them.
      kept: (() => { const before = JSON.stringify(groups), soon = R.leavingTitles(R.rankCandidates(groups), 3)
        everyWay.forEach(x => R.sortGroups(ordered, x)); R.searchGroups(ordered, 'film 1')
        return same(JSON.parse(before), JSON.parse(JSON.stringify(groups))) && same(soon, R.leavingTitles(R.rankCandidates(groups), 3))
          && same(ordered.map(g => g.id), R.rankOrder(groups).map(g => g.id)) })(),
      byRank: same(R.sortGroups(ordered, { key: 'rank', flip: false }).map(g => g.id), ordered.map(g => g.id)),
      clicks: [['rank', 'size'], ['size', 'size'], ['size', 'upload'], ['size', 'rank']].map(([from, key]) => {
        const n = R.nextSort({ key: from, flip: false }, key); return [n.key, n.flip, R.sortDir(n)] }),
      search: ['film 1', 'FILM-1', 's02', 'show 14 S02', 'show s09', '', '  ', 'nothing here'].map(q => R.searchGroups(groups, q).map(g => g.id)),
      folded: ['amelie', 'its', "it's", 'and others'].map(q => R.searchGroups([
        { title: 'Amélie', sub: '2001', others: [], units: [] }, { title: "It’s Here", sub: '', others: ['Amelie and Others'], units: [] }], q).length),
      searchIgnored: [R.searchIgnored([{ title: 'Film 9', sub: '2009' }, { title: 'Show 4', sub: 'Whole show' }], 'show whole').length, R.searchIgnored([{ title: 'a', sub: '' }], '').length],
      columns: [1152, 974, 973, 914, 850, 790, 716, 594, 100].map(px => R.columnsFor(px, 'rank')),
      columnsSorted: R.columnsFor(100, 'seeded'),
      watchedOf: [0, 1, 4, 6, 9, 14].map(i => R.watchedOf(groups.find(g => g.id === i))),
      parts: groups.filter(g => g.pile === 'candidate').map(g => [g.id, R.scoreOf(g), R.scoreParts(g, prefs)]),
      partsOff: (() => { const p = ['size', 'watch', 'yield', 'age'].reduce((q, k) => R.withWeight(q, k, 0), prefs)
        const g = R.buildGroups(payload, p).find(x => x.id === 9); return [R.scoreOf(g), R.scoreParts(g, p).map(x => [x.points, x.max])] })(),
      partsEvery: [0, 1, 2, 3].flatMap(size => [0, 1, 2, 3].flatMap(watch => [0, 1, 2, 3].flatMap(y => [0, 1, 2, 3].flatMap(age => {
        const p = { ...prefs, preset: 'custom', weights: { size, watch, yield: y, age } }
        return R.buildGroups(payload, p).filter(g => g.score != null).filter(g => {
          const parts = R.scoreParts(g, p)
          return parts.reduce((s, x) => s + x.points, 0) !== R.scoreOf(g) || parts.reduce((s, x) => s + x.max, 0) !== 100
            || parts.some(x => x.points < 0 || x.points > x.max + 1)
        }).map(g => [size, watch, y, age, g.id])
      })))),
      noParts: R.scoreParts(groups.find(g => g.id === 1), prefs),
      deletable: groups.filter(R.deletable).map(g => g.id),
      states: ['uploading', 'stalledUP', 'forcedUP', 'queuedUP', 'stoppedUP', 'pausedUP', 'moving', 'checkingUP', 'missingFiles', 'error', 'downloading'].map(R.regStateText),
      spans: [null, 0, 0.4, 12, 200, 800].map(R.spanText),
      perFile: (() => { const p = { ...R.withPreset(prefs, 'space'), sizeBy: 'file' }
        const gs = R.buildGroups(payload, p); return [gs[13].measure / GB, gs[13].freed / GB, gs[13].files,
          R.filterGroups(gs, { size: { min: '2', max: '30', unit: 'GB' } }).map(g => g.id)] })(),
      typical: w.typical,
      say: [w.say(39), w.say(38), w.say(37), other.say(39)],
      saySeries: [
        gsay([series({ c: { cls: 'abandoned', last: today - 200, finished: 5, of: 8, best: 40 } })]),
        gsay([series({ c: { cls: 'done', last: today - 500, finished: 8, of: 8, best: 100 } }), series({ c: { cls: 'done', last: today - 500, finished: 8, of: 8 } })]),
        gsay([series({ c: { cls: 'shelf', last: null } })]),
        gsay([series({ added: null, c: { cls: 'shelf', last: null } })]),
      ],
      when: [R.whenText(100, 100), R.whenText(99, 100), R.whenText(50, 100), R.whenText(today - 400, today)],
      long: [0, 1, 59, 60, 730, 731].map(R.durationText),
    }
  })(),
  since: [R.uploadSince(payload, 90), R.uploadSince(payload, 30), R.uploadSince({ today: payload.today }, 90)],
  est: { all8: [estAll[8].yieldEstimated, estAll[8].yieldSince, estAll[8].yieldSpan, estAll[8].yieldBytes],
         all9: estAll[9].yieldEstimated, a8: estA[8].yieldEstimated, plain8: groups[8].yieldEstimated,
         since: R.uploadSince(estPayload, 90),
         before: [R.uploadEstimatedBefore(estPayload, 90), R.uploadEstimatedBefore(estPayload, 30),
                  R.uploadEstimatedBefore(payload, 90),
                  R.uploadEstimatedBefore({ ...estPayload, uploads: { estimated: true } }, 90)] },
  seasonCases: payload.season_cases.map(u => R.classifyUnit(u, ctx)),
  regularCases: payload.regular_cases.map(u => R.classifyUnit(u, ctx)),
  regularGap14: payload.regular_cases.map(u => R.classifyUnit(u, { ...ctx, prefs: { ...prefs, regularGapDays: 14 } })),
  gates: R.GATES,
  busy: [busyCls.cls, busyMs],
  prefs: [R.normalizePrefs({ version: 1, preset: 'custom', weights: { size: 3, watch: 0, yield: 9, age: 'x' }, window: 45, newDays: -1, doneMonths: 12 }),
          R.normalizePrefs({ version: 0, preset: 'space' }),
          R.normalizePrefs({ version: 1, preset: 'seed', weights: { size: 0 } }),
          R.readPrefs(thrower), R.readPrefs(store)],
  wrote: (() => { R.writePrefs(thrower, prefs); return 'ok' })(),
  seasons: [R.seasonLabel([1, 2, 3]), R.seasonLabel([0, 1, 2, 5]), R.seasonLabel([3]), R.seasonLabel([])],
  ago: [R.agoText(100, 100), R.agoText(100, 90), R.agoText(400, 100), R.agoText(1000, 100), R.agoText(3000, 100), R.agoText(1, null)],
  days: [R.dayText(R.isoDay('2026-11-01'), payload.today), R.dayText(R.isoDay('2025-02-03'), payload.today)],
}))
"""


class PruneRulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = shutil.which('node')
        if not node:
            if os.environ.get('CI'):
                raise AssertionError('node is needed to run the Prune rules and is on GitHub runners')
            raise unittest.SkipTest('node is not installed')
        out = subprocess.run([node, '--input-type=module', '-e', SCRIPT, Path(RULES).as_uri()],
                             input=json.dumps({'payload': PAYLOAD}),
                             capture_output=True, text=True, encoding='utf-8', timeout=60)
        if out.returncode != 0:
            raise AssertionError(out.stderr)
        cls.got = json.loads(out.stdout.strip().splitlines()[-1])
        cls.g = {g['id']: g for g in cls.got['groups']}

    def test_each_unit_gets_its_class(self):
        classes = [c['cls'] for c in self.got['classes']]
        self.assertEqual(classes, [
            'unknown', 'kept', 'seasonal', 'regular', 'inprogress', 'recent', 'upnext',
            'inprogress', 'new', 'done', 'abandoned', 'shelf', 'shelf', 'shelf', 'done', 'shelf',
            'done', 'inprogress', 'new', 'shelf'])
        self.assertEqual(self.got['classes'][2]['note'], 'December')
        self.assertEqual(self.got['classes'][18]['note'], 'age_unknown')
        self.assertEqual(self.got['classes'][0]['note'], 'not_in_plex')

    def test_unknown_is_its_own_pile_and_never_a_candidate(self):
        self.assertEqual(self.g[0]['pile'], 'unknown')

    def test_a_group_is_a_candidate_only_when_every_unit_is(self):
        self.assertEqual(self.g[13]['pile'], 'candidate')
        self.assertEqual(self.g[13]['sub'], 'S01–S02')
        self.assertEqual(self.g[14]['pile'], 'protected')
        self.assertEqual(self.g[14]['cls'], 'inprogress')
        self.assertEqual(self.g[6]['pile'], 'protected')

    def test_the_gates_protect_and_say_why(self):
        self.assertEqual(self.g[11]['pile'], 'protected')
        self.assertEqual(self.g[11]['reasons'],
                         [{'kind': 'hnr', 'tracker': 'h.example', 'days': 5, 'min': 14}])
        self.assertEqual(self.g[12]['reasons'],
                         [{'kind': 'seeders', 'tracker': 'a.example', 'seeders': 1}])

    def test_a_group_held_only_by_a_gate_names_it(self):
        self.assertEqual(self.g[11]['gate'], 'hnr')
        self.assertEqual(self.g[12]['gate'], 'seeders')
        self.assertEqual(self.g[11]['cls'], 'shelf', 'the watch class is still worked out')
        self.assertIsNone(self.g[6]['gate'], 'a title protects it, not a gate')
        self.assertIsNone(self.g[8]['gate'])
        self.assertEqual(set(self.got['gates']), {'client', 'hnr', 'seeders'})

    def test_seasonal_is_a_rewatch_at_the_same_time_of_year(self):
        got = [(c['cls'], c['note']) for c in self.got['seasonCases']]
        self.assertEqual(got[0][0], 'abandoned', 'a binge over New Year is one watch')
        self.assertEqual(got[1][0], 'done', 'one slow watch-through, finished a year ago')
        self.assertEqual(got[2], ('seasonal', 'December'))
        self.assertEqual(got[3], ('seasonal', 'December'))
        self.assertEqual(got[4][0], 'done', 'no return for three years')
        self.assertNotEqual(got[5][0], 'seasonal', 'no episode number, nothing to match')

    def test_a_season_watched_through_once_is_never_regular(self):
        """P16 amendment 1: Regular is watching again. A season with every
        episode finished, none again weeks later, is one watch, however long
        it took, so it follows Watched recently's priority, not Regular's."""
        got = [c['cls'] for c in self.got['regularCases']]
        self.assertEqual(got[0], 'recent', 'the pilot, then the rest a month later')
        self.assertEqual(self.got['regularCases'][0]['span'], 40, 'its plays still span 40 days')
        self.assertEqual(got[1], 'regular', 'an episode watched again 40 days later')
        self.assertEqual(got[2], 'recent', 'a resume the next day is no rewatch')
        self.assertEqual(got[3], 'regular', 'an episode unfinished: no telling, so its span decides')
        self.assertEqual(got[4], 'regular', 'no episode numbers: no telling')
        self.assertEqual(got[5], 'recent', 'back 20 days later, under the 30-day gap')
        self.assertEqual(got[6], 'regular', 'a later play with no episode number could be a rewatch')
        gap14 = [c['cls'] for c in self.got['regularGap14']]
        self.assertEqual(gap14[5], 'regular', 'back 20 days later, over a 14-day gap')
        self.assertEqual(gap14[0], 'recent', 'one pass is one pass whatever the gap')
        self.assertEqual(self.got['classes'][3]['cls'], 'regular', 'a film finished twice is a rewatch')

    def test_a_client_that_did_not_answer_protects_every_group_with_a_torrent(self):
        offline = {gid: (pile, kinds, gate) for gid, pile, kinds, gate in self.got['offline']}
        self.assertEqual(offline[9], ('protected', ['client'], 'client'))
        self.assertEqual(offline[16][0], 'candidate', 'no torrent: nothing to check')

    def test_freed_is_the_library_less_what_is_held_and_the_torrents_own(self):
        self.assertEqual(self.g[8]['freed'], 42 * GB)
        self.assertEqual(self.g[16]['freed'], 20 * GB)
        self.assertEqual(self.g[16]['held'], 10 * GB)
        self.assertEqual(self.g[16]['copies'], 2)

    def test_yield_counts_every_tracker_until_some_are_picked_and_says_since_when(self):
        g = self.g[8]
        self.assertEqual(g['yieldBytes'], 560 * GB)
        self.assertEqual(g['outside'], [])
        self.assertTrue(g['onPicked'] and g['yieldKnown'])
        self.assertEqual(g['yieldSince'], (date(2026, 11, 1) - date(1970, 1, 1)).days)
        self.assertEqual(self.g[10]['gone'], 1)
        self.assertEqual(self.g[10]['live'], 1)

    def test_a_picked_tracker_is_the_only_upload_that_counts(self):
        self.assertEqual(self.got['picked'], ['a.example'], 'a tracker no longer listed drops out')
        a = {g['id']: g for g in self.got['groupsA']}
        self.assertEqual(a[8]['yieldBytes'], 60 * GB)
        self.assertEqual(a[8]['outside'], ['u.example'])
        # Seeded on another tracker only: nothing up on the one picked.
        self.assertEqual((a[11]['yieldBytes'], a[11]['onPicked'], a[11]['outside']),
                         (0, False, ['h.example']))
        self.assertEqual(a[11]['reasons'], self.g[11]['reasons'], "a pick never lifts a tracker's minimum")
        self.assertEqual(set(self.got['rankSeedA']), {8, 9, 10, 13, 16})

    def test_no_upload_and_some_upload_split_the_titles_and_unknown_is_in_neither(self):
        self.assertEqual(self.got['some'], [8])
        self.assertEqual(sorted(self.got['none'] + self.got['some']), list(range(len(self.g))))
        self.assertEqual(self.got['all'], len(self.g))
        self.assertIn(15, self.got['none'], 'not seeding at all is no upload')
        # The client didn't answer: a title with a torrent hasn't uploaded
        # nothing, it's unknown, so it's in neither (P1).
        with_regs = {8, 9, 10, 11, 12, 13}
        self.assertFalse(with_regs & set(self.got['noneUnasked']))
        self.assertEqual(self.got['someUnasked'], [])
        self.assertIn(0, self.got['noneUnasked'])

    def test_the_filter_falls_back_and_stays_in_the_session(self):
        empty, bad, blocked, stored, gone = self.got['filters']
        none = {'plays': 'all', 'idle': 0, 'trackers': [], 'show': 'all',
                'size': {'min': '', 'max': '', 'unit': 'GB'}}
        self.assertEqual(empty, none)
        self.assertEqual(bad, {**none, 'trackers': ['a']})
        self.assertEqual(blocked, none)
        self.assertEqual(stored, {**none, 'trackers': ['u.example'], 'show': 'none'})
        self.assertEqual(gone, [], 'every picked tracker gone: every tracker counts, never none')

    def test_upload_since_is_said_only_inside_the_window(self):
        first = (date(2026, 11, 1) - date(1970, 1, 1)).days
        self.assertEqual(self.got['since'], [first, None, None])

    def test_an_estimated_window_is_the_whole_window_and_says_so(self):
        """P14: the server estimated the upload before the first point, so the
        window reaches back all the way and the figure is marked as a guess
        only when a counted torrent's is."""
        e = self.got['est']
        self.assertEqual(e['all8'], [True, None, 90, 560 * GB])
        self.assertFalse(e['all9'])
        self.assertFalse(e['a8'], "an estimate on a tracker not picked doesn't count")
        self.assertFalse(e['plain8'], 'a payload from before P14 estimates nothing')
        self.assertIsNone(e['since'])
        first = (date(2026, 11, 1) - date(1970, 1, 1)).days
        self.assertEqual(e['before'], [first, None, None, TODAY])

    def test_age_falls_back_to_the_torrent_and_none_reads_none(self):
        self.assertIsNone(self.g[15]['ageDays'])
        self.assertEqual(self.g[8]['ageDays'], 500)

    def test_the_presets_rank_differently(self):
        cands = {8, 9, 10, 13, 16}
        for key in ('ranked', 'rankSpace', 'rankSeed', 'rankSize'):
            self.assertEqual(set(self.got[key]), cands, key)
        # Size alone leads with the biggest. Seed-first puts the one earning
        # last; Space saver weighs its size against that and ranks it higher.
        self.assertEqual(self.got['rankSize'][0], 8)
        self.assertEqual(self.got['rankSeed'][-1], 8)
        self.assertLess(self.got['rankSpace'].index(8), self.got['rankSeed'].index(8))
        self.assertTrue(all(self.g[i]['score'] is not None for i in cands))
        self.assertTrue(all(self.g[i]['score'] is None for i in set(self.g) - cands))

    def test_a_show_watched_all_year_classifies_at_once(self):
        cls, ms = self.got['busy']
        self.assertEqual(cls, 'regular')
        self.assertLess(ms, 200)

    def test_prefs_fall_back_one_key_at_a_time(self):
        custom, old, seed, blocked, stored = self.got['prefs']
        self.assertEqual(custom['preset'], 'custom')
        self.assertEqual(custom['weights'], {'size': 3, 'watch': 0, 'yield': 1, 'age': 1})
        self.assertEqual(custom['window'], 90)
        self.assertEqual(custom['newDays'], 60)
        self.assertEqual(custom['doneMonths'], 12)
        self.assertEqual(old['preset'], 'watched', 'another version is not read')
        self.assertEqual(seed['weights'], {'size': 1, 'watch': 1, 'yield': 3, 'age': 0},
                         "a preset's weights are the preset's")
        self.assertEqual(blocked['preset'], 'watched')
        self.assertEqual(stored['preset'], 'custom')
        self.assertEqual(stored['weights']['yield'], 0)
        self.assertEqual(self.got['wrote'], 'ok')

    # ── P21, P23: Leaving Soon, and the ranking the page opens on ───────────

    def test_the_page_opens_on_watched_and_a_ranking_picked_stays_picked(self):
        fresh, v1_watched, v1_space, v1_seed, v2_watched, v2_custom, v2_moved, v3_custom, v4 = self.got['p21']['prefs']
        self.assertEqual((fresh['version'], fresh['preset']), (3, 'watched'))
        self.assertEqual(fresh['weights'], {'size': 1, 'watch': 3, 'yield': 1, 'age': 1})
        self.assertEqual(v1_watched['preset'], 'watched')
        self.assertEqual((v1_watched['window'], v1_watched['classes']['shelf']), (30, 'never'),
                         'the rest of an older pref is kept')
        self.assertEqual((v1_space['preset'], v1_space['window']), ('space', 30))
        self.assertEqual(v1_seed['preset'], 'seed')
        self.assertEqual(v2_watched['preset'], 'watched')
        self.assertEqual(v2_custom['preset'], 'watched', "version 2's Custom was its default, not a pick")
        self.assertEqual((v2_custom['window'], v2_custom['classes']['shelf']), (30, 'never'))
        self.assertEqual((v2_moved['preset'], v2_moved['weights']['size']), ('custom', 3),
                         'a weight moved is a pick, and a stored Normal reads as High')
        self.assertEqual(v3_custom['preset'], 'custom', 'Custom picked under version 3 is a pick')
        self.assertEqual(v4['preset'], 'watched', 'a version from the future is not read')

    def test_leaving_soon_is_the_top_n_as_ranked(self):
        p = self.got['p21']
        ranked = p['ranked']
        self.assertGreaterEqual(len(ranked), 3)
        self.assertEqual([t['units'] for t in p['titles']], [r[1] for r in ranked[:2]])
        for t, r in zip(p['titles'], ranked):
            self.assertTrue(t['title'].startswith(r[2]), 'a merged row names its first title')
            self.assertEqual(t['sub'], r[3])
        self.assertEqual(p['all'], len(ranked), 'past the end is every candidate')
        self.assertEqual(p['sizes'], [[10, 20, 50, 100], 20])

    def test_leaving_soon_says_what_has_moved_since_the_update(self):
        p = self.got['p21']
        ranked = p['ranked']
        d2, d3, none = p['diff2'], p['diff3'], p['none']
        # Top 2: the first is in; the third ranked, stored, has dropped out;
        # the second is new; the stored one no longer in the library is gone.
        self.assertEqual(d2['left'], 1, 'the third ranked is stored but not in the top 2')
        self.assertEqual(d2['fresh'], 1, 'the second ranked is not stored')
        self.assertEqual(d2['gone'], 1)
        self.assertEqual(d2['missing'], 1, 'Plex could not find one')
        self.assertEqual((d3['left'], d3['fresh'], d3['gone']), (0, 1, 1))
        self.assertEqual((none['left'], none['gone'], none['missing']), (0, 0, 0))
        self.assertEqual(none['fresh'], 2)
        since = dict((gid, s) for gid, s in p['since'])
        self.assertEqual(since[ranked[0][0]], '2026-12-01T10:00:00')
        self.assertEqual(since[ranked[2][0]], '2026-12-03T10:00:00')
        self.assertIsNone(since[ranked[1][0]])
        self.assertEqual(p['earliest'], '2026-12-01', 'a unit stored twice keeps its earliest date')

    # ── P16: each class's prune priority ────────────────────────────────────

    def test_a_class_set_to_never_is_protected_and_shows_as_that_class(self):
        got = {gid: (pile, cls) for gid, pile, cls in self.got['p16']['shelfNever']}
        self.assertEqual({gid for gid, (pile, _) in got.items() if pile == 'candidate'}, {8, 9})
        self.assertEqual(got[10], ('protected', 'shelf'))
        self.assertEqual(got[13], ('protected', 'shelf'), 'its done season goes with the shelf one it shares a torrent with')

    def test_a_protected_class_given_a_priority_is_a_candidate(self):
        got = {gid: (pile, cls) for gid, pile, cls in self.got['p16']['recentHigh']}
        self.assertEqual(got[5], ('candidate', 'recent'))
        self.assertEqual(self.g[5]['pile'], 'protected', 'Watched recently is protected by default')

    def test_the_priority_ranks_first_and_idle_time_within_it(self):
        """By watch history alone: Abandoned (High) leads and Done (Low) idle
        400 days trails the Shelf titles idle 900. Done High and Abandoned Low
        turn that round."""
        self.assertEqual(self.got['p16']['rankWatch'], [9, 10, 16, 13, 8])
        self.assertEqual(self.got['p16']['rankDoneFirst'], [8, 10, 16, 13, 9])

    def test_low_counts_half_as_much_as_high(self):
        self.assertEqual(self.got['p16']['levels'], ['never', 'low', 'high'])
        self.assertEqual(self.got['p16']['says'], [40, 50, 100, 100, 20, 35, 50, 0],
                         'a Low title left for two years draws level with a High one four months idle')

    def test_kept_and_unknown_take_no_priority(self):
        same_k, same_bad, kept, unknown = self.got['p16']['refused']
        self.assertTrue(same_k and same_bad)
        self.assertEqual((kept, unknown), ('protected', 'unknown'))

    def test_finished_is_the_share_the_user_sets(self):
        c = self.got['p16']['finished30']
        self.assertEqual((c['cls'], c['finished'], c['of'], c['best']), ('done', 1, 1, 30))
        self.assertEqual(self.got['classes'][10]['cls'], 'abandoned', 'at the default 85%')

    def test_a_row_knows_why_it_is_in_its_class(self):
        cs = self.got['classes']
        self.assertEqual((cs[10]['finished'], cs[10]['of'], cs[10]['best']), (0, 1, 30))
        self.assertEqual((cs[17]['finished'], cs[17]['of'], cs[17]['best']), (0, 3, 50))
        self.assertEqual((cs[14]['finished'], cs[14]['of']), (3, 3))
        self.assertEqual(cs[3]['span'], 80)

    def test_the_tally_counts_movies_and_seasons_and_what_each_gate_holds(self):
        t = self.got['p16']['tally']
        self.assertEqual(t['classes']['shelf']['n'], 5)
        self.assertEqual(t['classes']['done'], {'n': 3, 'bytes': 50 * GB})
        self.assertEqual(sum(c['n'] for c in t['classes'].values()), len(UNITS))
        self.assertEqual(t['gates'], {'client': 0, 'hnr': 1, 'seeders': 1})

    def test_the_classes_go_back_to_their_defaults_and_leave_the_ranking_alone(self):
        at, changed, threshold, back, weights = self.got['p16']['defaults']
        self.assertEqual((at, changed, threshold, back), (True, False, False, True))
        self.assertEqual(weights, {'size': 0, 'watch': 3, 'yield': 0, 'age': 0})

    def test_a_weight_is_off_low_or_high(self):
        scale, offScale, refused, taken = self.got['p16']['weightScale']
        self.assertEqual(scale, [0, 1, 3])
        self.assertEqual(offScale, [], 'the built-in rankings use the same scale')
        self.assertEqual((refused, taken), (1, 3))

    def test_stored_classes_fall_back_one_at_a_time(self):
        n = self.got['p16']['norm']
        self.assertEqual(n['classes']['shelf'], 'never')
        self.assertEqual(n['classes']['done'], 'low')
        self.assertEqual(self.got['p16']['stored'], {'shelf': 'low', 'done': 'high', 'recent': 'low'},
                         'a stored Normal is Low')
        self.assertNotIn('kept', n['classes'])
        self.assertEqual(n['finishedPct'], 85)
        old = self.got['p16']['normOld']
        self.assertEqual((old['preset'], old['newDays']), ('space', 30), 'prefs from before P16 still read')
        self.assertEqual(old['classes']['abandoned'], 'high')

    # ── P17, P23: the filters, the table, and what a row says ───────────────

    def test_every_option_holds_in_every_ranking(self):
        """P23: each ranking showed and applied its own options alone. Now all
        of them are on screen, so all of them apply."""
        p = self.got['p17']
        self.assertEqual(p['labels'], {'watched': 'Watched', 'seed': 'Seed-first', 'space': 'Space saver'})
        for none, not_seeding, measure, span in p['everyRanking']:
            self.assertEqual(none, [1, 10, 11, 12, 16], 'never played, a year idle, no upload, 5 GB a file and up')
            self.assertEqual(not_seeding, [1, 16])
            self.assertAlmostEqual(measure, 10 / 6)
            self.assertEqual(span, 30)

    def test_the_filters_keep_only_what_is_known_to_pass(self):
        p = self.got['p17']
        # 0 is Unknown: it hasn't gone unplayed, nobody can say (P1).
        # It was added 500 days ago, so *Not played for 1y* is the one it could slip into.
        self.assertNotIn(0, p['never'] + p['started'] + p['finished'] + p['idle12'])
        self.assertIn(8, p['idle12'])
        self.assertEqual(p['never'], [1, 7, 10, 11, 12, 15, 16])
        self.assertEqual(p['finished'], [2, 3, 5, 8])
        self.assertEqual(p['started'], [4, 6, 9, 13, 14])
        self.assertEqual(p['idle24'], [10, 11, 12, 16], '900 days; 13 was last played 500 days ago')
        self.assertEqual(p['over25'], [8], 'by what deleting it frees')
        self.assertEqual(p['not'], [0, 1, 2, 3, 4, 5, 6, 7, 14, 15, 16])
        self.assertFalse({8, 9, 10, 11, 12, 13} & set(p['notUnasked']), "couldn't ask is not 'not seeding'")
        trackers, idle, junk, cleared = p['filtered']
        self.assertEqual((trackers, idle, junk), (False, True, False))
        self.assertEqual((cleared['plays'], cleared['show'], cleared['trackers']), ('all', 'all', ['a.example']))

    def test_a_bar_is_the_share_of_the_library_a_title_is_further_out_than(self):
        """Longer is always more reason to prune: bigger, longer unplayed, less
        uploaded, older."""
        b = self.got['p17']['bars']
        self.assertEqual(b['top'], [
            ['size', 97.5, 3, True, False], ['idle', 97.5, 3, True, False],
            # 38 of the 39 with a torrent uploaded more.
            ['upload', 97.4, 3, True, False], ['age', 97.5, 3, True, False]])
        self.assertEqual([x[1:4] for x in b['mid'][:2]], [[50, 50, False], [50, 50, False]])
        self.assertEqual(b['none'][2][1:4], [97.4, 3, True], 'not seeding uploads nothing, like the lowest')
        self.assertEqual([x[4] for x in b['seed']], [False, False, False, True], 'Seed-first weighs age Off')
        self.assertFalse(self.got['p17']['allOff'], 'every weight Off ranks by size, so size is weighed')

    def test_down_a_sorted_column_the_bars_only_go_one_way(self):
        rows = self.got['p17']['monotone']
        self.assertEqual({k for k, *_ in rows}, {'size', 'idle', 'upload', 'age'})
        for key, flip, one_way, varied in rows:
            self.assertTrue(one_way and varied, (key, flip))

    def test_a_small_library_is_compared_with_nothing(self):
        self.assertEqual(self.got['p17']['small'], [None, None])

    def test_a_sort_starts_prune_ward_and_puts_what_is_not_known_last(self):
        p = self.got['p17']
        every = sorted(self.g)
        for key, order in p['sorts'].items():
            self.assertEqual(sorted(order), every, key)
            nulls = p['nulls'][key.rstrip('-')]
            self.assertEqual(set(order[len(order) - len(nulls):]), set(nulls), f'{key}: last both ways, never as 0')
        self.assertIn(0, p['nulls']['idle'], 'a title Plex can\'t place was never "unplayed for" anything')
        self.assertIn(0, p['nulls']['watched'])
        self.assertIn(0, p['nulls']['state'])
        self.assertIn(15, p['nulls']['age'])
        self.assertEqual(p['sorts']['size'][0], 8, 'biggest first')
        self.assertEqual(p['sorts']['upload'][-1 - len(p['nulls']['upload'])], 8, 'the most uploaded last')
        self.assertEqual(p['sorts']['state'][0], 9, 'Abandoned is High')
        self.assertEqual(p['sorts']['watched'][:2], [i for i in self.got['ranked'] if i in (10, 16)], 'never played first, tied ones by rank')
        self.assertEqual(p['sorts']['title-'][0], 6, 'Z to A: Show 7 after Show 14 and 16')
        self.assertEqual(p['clicks'], [['size', False, 'desc'], ['size', True, 'asc'], ['upload', False, 'asc'],
                                       ['rank', False, None]])

    def test_sorting_and_searching_never_move_a_rank_or_leaving_soon(self):
        p = self.got['p17']
        self.assertTrue(p['kept'] and p['byRank'])
        piles = [pile for _, pile in p['ordered']]
        self.assertEqual(piles, sorted(piles, key=['candidate', 'protected', 'unknown'].index))
        self.assertEqual([i for i, pile in p['ordered'] if pile == 'candidate'], self.got['ranked'])

    def test_a_search_reads_every_title_and_season_of_a_row(self):
        film1, same, s02, pack, none, empty, blank, nothing = self.got['p17']['search']
        self.assertEqual(film1, same)
        self.assertIn(1, film1)
        self.assertEqual(s02, [6, 13, 14])
        self.assertEqual(pack, [13], 'S02 is inside a row reading S01–S02')
        self.assertEqual((none, nothing), ([], []))
        self.assertEqual(len(empty), len(self.g))
        self.assertEqual(len(blank), len(self.g))
        self.assertEqual(self.got['p17']['folded'], [2, 1, 1, 1])
        self.assertEqual(self.got['p17']['searchIgnored'], [1, 0])

    def test_a_narrow_table_gives_up_columns_in_order_and_never_the_sorted_one(self):
        full, at, less, *rest = self.got['p17']['columns']
        self.assertEqual(full, ['pick', 'rank', 'title', 'state', 'size', 'idle', 'watched', 'upload', 'seeders', 'seeded', 'age'])
        self.assertEqual(at, full)
        gone = [set(full) - set(c) for c in (less, *rest)]
        self.assertEqual(gone, [{'seeded'}, {'seeded'}, {'seeded', 'seeders'}, {'seeded', 'seeders', 'age'},
                                {'seeded', 'seeders', 'age', 'watched'}, {'seeded', 'seeders', 'age', 'watched', 'state'},
                                {'seeded', 'seeders', 'age', 'watched', 'state', 'upload'}])
        self.assertIn('seeded', self.got['p17']['columnsSorted'])

    def test_watched_says_how_much_of_it_anyone_finished(self):
        unknown, never, film, show, part, pack = self.got['p17']['watchedOf']
        self.assertIsNone(unknown)
        self.assertEqual((never['text'], never['share']), ('Never', 0))
        self.assertEqual((film['text'], part['text']), ('40%', '30%'))
        self.assertEqual((show['text'], pack['text']), ('1 of 6', '3 of 6'))

    def test_the_points_add_up_to_the_score(self):
        p = self.got['p17']
        self.assertEqual({gid for gid, *_ in p['parts']}, {8, 9, 10, 13, 16})
        for gid, score, parts in p['parts']:
            self.assertEqual(sum(x['points'] for x in parts), score, gid)
            self.assertEqual(sum(x['max'] for x in parts), 100)
            self.assertEqual([x['key'] for x in parts], ['size', 'watch', 'yield', 'age'])
            self.assertTrue(all(0 <= x['says'] <= 100 for x in parts))
        self.assertEqual(p['partsEvery'], [], 'at every mix of weights')
        score, parts = p['partsOff']
        self.assertEqual(parts, [[score, 100], [0, 0], [0, 0], [0, 0]], 'every weight Off goes by size')
        self.assertIsNone(p['noParts'], 'only a candidate has a score')

    def test_a_title_only_its_class_protects_can_be_picked_by_hand(self):
        """Kept, Unknown, seed time owed and last seeders still block (P23)."""
        can = self.got['p17']['deletable']
        self.assertEqual(can, [2, 3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 15, 16])
        offline = {gid for gid, pile, kinds, gate in self.got['offline'] if 'client' in kinds}
        self.assertTrue(offline, 'the client not answering is a reason, and a reason blocks')

    def test_words_for_states_and_spans(self):
        p = self.got['p17']
        self.assertEqual(p['states'], ['Seeding', 'Seeding', 'Seeding', 'Queued to seed', 'Stopped', 'Stopped',
                                       'Moving', 'Checking', 'Files missing', 'Errored', 'Downloading'])
        self.assertEqual(p['spans'], [None, '<1d', '<1d', '12d', '6mo', '2y'])

    def test_a_tracker_picked_is_what_the_sentence_means(self):
        p = self.got['p17']
        self.assertTrue(p['say'][3].endswith("It isn't seeding on b.example."), p['say'][3])

    def test_size_per_file_ranks_and_filters_by_the_average_file(self):
        measure, freed, files, kept = self.got['p17']['perFile']
        self.assertAlmostEqual(measure, freed / files)
        self.assertEqual(files, 6)
        self.assertNotIn(13, kept, '1.7 GB a file, though 10 GB in all')
        self.assertNotIn(8, kept, '42 GB')
        self.assertIn(9, kept)

    def test_the_typical_title_is_the_librarys_median(self):
        self.assertEqual(self.got['p17']['typical'], {
            'size': 20 * GB, 'idle': 390, 'age': 490, 'upload': 20 * GB, 'seeders': 12, 'seeded': 400})

    def test_a_candidate_is_told_in_sentences(self):
        top, none, stopped, _ = self.got['p17']['say']
        self.assertEqual(top, "Watched to the end, last played in May 2025. Added in January 2025. It's been seeding on "
                              "a.example for 13 months with 12 seeders, and uploaded nothing in the last 90 days.")
        self.assertTrue(none.endswith("It isn't seeding."), none)
        self.assertIn("It's stopped on a.example after seeding 13 months", stopped)
        self.assertIn('uploaded about 2 GB', stopped)
        part, pack, shelf, undated = self.got['p17']['saySeries']
        self.assertTrue(part.startswith('5 of 8 episodes finished, last played in May 2026. Added in November 2025.'), part)
        self.assertTrue(pack.startswith('S02: Every episode finished, last played in July 2025. Its newest file was added in November 2025.'), pack)
        self.assertEqual(shelf, "Nobody's played it since it was added in November 2025. It isn't seeding.")
        self.assertIn("when it was added isn't known", undated)

    def test_an_ignored_title_is_in_no_pile_and_one_deleted_since_the_scan_is_gone(self):
        film, show, deleted, pack, other = self.got['p18']['piles']
        self.assertEqual((film, show), ('ignored', 'ignored'))
        self.assertIsNone(deleted)
        self.assertIsNone(pack, 'a group goes whole, so one deleted season takes its row')
        self.assertEqual(other, 'candidate')

    def test_an_ignored_title_still_counts_in_its_class(self):
        # Film 9, Show 14 season 1 and Show 16 season 1. The last was deleted;
        # the other two are only ignored.
        self.assertEqual(self.got['p18']['tally'], [3, 2])

    def test_the_ignored_list_is_newest_first_and_says_what_each_holds_back(self):
        self.assertEqual(self.got['p18']['rows'], [['left', 0, 0], ['show', 1, 10], ['film', 1, 42]])

    def test_both_languages_cover_the_same_titles(self):
        self.assertEqual(self.got['p18']['covers'],
                         [prune.ignored_by([{'units': [e]}], [u]) is not None for e, u in IGNORE_CASES])
        self.assertEqual(self.got['p18']['pack'], ['film', None, None])

    def test_what_ignoring_posts_is_what_the_server_reads(self):
        pack, film = self.got['p18']['entries']
        self.assertEqual(pack, {'units': [['sonarr', 'sonarr', 14, 1], ['sonarr', 'sonarr', 14, 2]],
                                'title': 'Show 14', 'sub': 'S01–S02'})
        self.assertEqual(film['units'], [['radarr', 'radarr', 9, None]])
        self.assertEqual(self.got['p18']['merged'][0]['title'], 'One and 2 more')
        self.assertEqual(self.got['p18']['shows'], [
            {'units': [['sonarr', 'sonarr', 14, None]], 'title': 'Show 14', 'sub': 'Whole show'},
            {'units': [['sonarr', 'sonarr', 7, None]], 'title': 'Show 7', 'sub': 'Whole show'}])
        for e in self.got['p18']['entries'] + self.got['p18']['shows']:
            self.assertEqual(prune.clean_units(e['units']), e['units'])

    def test_a_selection_is_the_rows_on_screen_and_splits_what_can_be_deleted(self):
        self.assertEqual(self.got['p18']['sel'], {
            'titles': [0, 6, 10], 'doomed': [6, 10], 'byHand': [6], 'blocked': 1, 'freed': 30,
            'shows': ['Show 7'], 'ignored': ['film'], 'pruned': ['old']})

    def test_a_row_keeps_its_key_whatever_order_the_scan_lists_it_in(self):
        self.assertTrue(self.got['p18']['sameKeys'])
        self.assertTrue(self.got['p18']['unique'])

    def test_times_in_words(self):
        self.assertEqual(self.got['p17']['when'], ['today', '1 day ago', '50 days ago', 'in November 2025'])
        self.assertEqual(self.got['p17']['long'],
                         ['less than a day', '1 day', '59 days', '1 month', '23 months', '2 years'])

    def test_labels(self):
        self.assertEqual(self.got['seasons'], ['S01–S03', 'Specials, S01–S02, S05', 'S03', ''])
        self.assertEqual(self.got['ago'], ['today', '10d', '9mo', '2y', '7y', None])
        self.assertEqual(self.got['days'], ['Nov 1', 'Feb 3, 2025'])
