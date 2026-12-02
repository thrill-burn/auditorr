"""Rounds' page rules (`frontend/src/components/roundsRules.js`), run under node
against a payload the real `rounds.build_state` wrote (2026-11-28).

The record merges a milestone into its rung's row, the running total is walked
back from the rank, "since your last visit" compares the server's own stamps,
and pins lead "Closest to unlocking". All of it is pure, so it is held here
rather than by looking at the page. A machine without node skips; CI without it
fails, as the library map's rules do."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

import rounds

GB = 1024 ** 3
TB = 1024 ** 4

RULES = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                     'frontend', 'src', 'components', 'roundsRules.js')

SCRIPT = r"""
const R = await import(process.argv[1])
let s = ''
for await (const c of process.stdin) s += c
const { payload, seen, pins, fullPins, sixth } = JSON.parse(s)
const entries = R.recordEntries(payload)
const thrower = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
const junk = v => ({ getItem: () => v })
const dates = R.earnedDates(payload.history)
const hoard = payload.ladders.find(l => l.id === 'hoard')
console.log(JSON.stringify({
  entries,
  fresh: R.newSince(entries, seen).map(e => e.key),
  freshNone: R.newSince(entries, null).length,
  freshSameDay: R.newSince(entries, { at: '2026-10-08T08:00:00' }).map(e => [e.kind, e.id]),
  summary: R.sinceSummary(R.newSince(entries, seen)),
  newest: R.newestAt(payload.history),
  dates,
  dateEarned: R.dateFor(dates, 'rung', 'auditor:1', true),
  dateBefore: R.dateFor(dates, 'rung', 'hoard:1', true),
  dateLocked: R.dateFor(dates, 'rung', 'hoard:1', false),
  closestNone: R.closestRows(payload.ladders, payload.feats, []),
  closestPins: R.closestRows(payload.ladders, payload.feats, pins),
  closestFull: R.closestRows(payload.ladders, payload.feats, fullPins),
  toggleFull: R.togglePin(fullPins, sixth),
  toggleOff: R.togglePin(fullPins, fullPins[0]),
  shown: payload.feats.filter(R.shownFeat).map(f => f.id),
  pinnable: payload.feats.filter(R.pinnableFeat).map(f => f.id),
  maxedPinnable: R.pinnableLadder({ ...hoard, maxed: true }),
  reads: [R.readPins(thrower), R.readPins(null), R.readPins(junk('{"a":1}')), R.readPins(junk('["ladder:hoard",3]')),
          R.readSeen(thrower), R.readSeen(junk('not json')), R.readSeen(junk('{"at":"2026-10-01T00:00:00"}'))],
  writes: (() => { R.writePins(thrower, ['x']); R.writeSeen(thrower, payload.history); R.writeSeen(null, payload.history); return 'ok' })(),
  singular: [R.singularise('1', 'audits completed'), R.singularise('1', 'swaps complied with'),
             R.singularise('1', 'spotless'), R.singularise('2', 'audits completed'), R.singularise('1', 'boxes')],
}))
"""

# A record crafted to hold each case once: a rung and its milestone at one
# stamp, a milestone a day after its rung, a plain feat, a milestone named like
# its rung, a rung whose stamp is spelt with a space (a run's `ran_at`), and the
# marker an upgraded install opens with.
HISTORY = [
    {'at': '2026-10-01T10:00:00', 'kind': 'prior', 'rungs': 5, 'feats': 2},
    {'at': '2026-10-02T10:00:00', 'kind': 'rung', 'id': 'auditor', 'n': 1},
    {'at': '2026-10-02T10:00:00', 'kind': 'feat', 'id': 'first_contact'},
    {'at': '2026-10-05T09:00:00', 'kind': 'rung', 'id': 'auditor', 'n': 5},
    {'at': '2026-10-06T09:00:00', 'kind': 'feat', 'id': 'ten_audits'},
    {'at': '2026-10-07T09:00:00', 'kind': 'feat', 'id': 'night_owl'},
    {'at': '2026-10-08 09:00:00', 'kind': 'rung', 'id': 'diplomat', 'n': 3},
    {'at': '2026-10-08T09:00:00', 'kind': 'feat', 'id': 'small_circle'},
]


def _payload():
    here = os.path.dirname(os.path.abspath(__file__))
    cfg = {'TORRENT_SOURCE': 'qbit', 'QB_HOST': 'http://qb', 'MEDIA_PATH': here, 'LOCAL_PATH': here,
           'SONARR_URL': 'http://sonarr', 'SONARR_API_KEY': 'k'}
    det = {'total_media_size': 2 * TB, 'hardlinked_media_size': TB, 'total_torrents_size': TB,
           'orphaned_torrent_count': 0, 'not_imported_count': 0, 'duplicate_count': 0,
           'dead_seed_count': 0, 'media_file_count': 900, 'torrent_file_count': 900}
    res = {'dashboard': {'score': 90.0, 'status': 'Great', 'current': {'details': det}},
           'tracker_file_stats': {f't{i}.cc': {'seeding_size': 300 * GB, 'seeding_count': 50} for i in range(3)}}
    runs = [{'ran_at': '2026-10-02T10:00:00', 'status': 'ok', 'health_score': 90.0,
             'trigger': 'manual', 'duration_seconds': 300} for _ in range(12)]
    progress = {'history': HISTORY, 'orphan_kills': 4, 'dupe_kills': 3,
                'feats_earned': ['first_contact', 'ten_audits', 'night_owl', 'small_circle']}
    return rounds.build_state(cfg, res, runs, progress=progress)


class RoundsRulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = shutil.which('node')
        if not node:
            if os.environ.get('CI'):
                raise AssertionError('node is needed to run the Rounds rules and is on GitHub runners')
            raise unittest.SkipTest('node is not installed')
        cls.payload = _payload()
        cls.pins = ['feat:fifteen_kills', 'ladder:hoard', 'feat:first_contact', 'feat:night_owl', 'ladder:nope']
        valid = [l['id'] for l in cls.payload['ladders'] if not l['maxed']]
        cls.full = [f'ladder:{lid}' for lid in valid[:5]]
        sixth = f'ladder:{valid[5]}'
        out = subprocess.run(
            [node, '--input-type=module', '-e', SCRIPT, Path(RULES).as_uri()],
            input=json.dumps({'payload': cls.payload, 'seen': {'at': '2026-10-06T09:00:00', 'on': '2026-10-06T20:00:00.000Z'},
                              'pins': cls.pins, 'fullPins': cls.full, 'sixth': sixth}),
            capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise AssertionError(out.stderr)
        cls.got = json.loads(out.stdout.strip().splitlines()[-1])

    def _entry(self, kind, id_, n=None):
        return next(e for e in self.got['entries']
                    if e['kind'] == kind and e.get('id') == id_ and (n is None or e.get('n') == n))

    def test_a_milestone_rides_its_rung_on_the_same_day(self):
        rung = self._entry('rung', 'auditor', 1)
        auditor = next(l for l in self.payload['ladders'] if l['id'] == 'auditor')
        contact = next(f for f in self.payload['feats'] if f['id'] == 'first_contact')
        self.assertEqual(rung['milestone'], {'label': contact['label'], 'points': contact['points'], 'same': False})
        self.assertEqual(rung['points'], auditor['tiers'][0]['points'] + contact['points'])
        self.assertFalse(any(e['kind'] == 'feat' and e.get('id') == 'first_contact' for e in self.got['entries']))

    def test_a_milestone_from_another_day_keeps_its_own_row(self):
        own = self._entry('feat', 'ten_audits')
        self.assertEqual((own['rung']['ladder'], own['rung']['n']), ('auditor', 5))
        self.assertIsNone(self._entry('rung', 'auditor', 5)['milestone'])

    def test_a_milestone_named_like_its_rung_says_so(self):
        # Merged across the two spellings of one day's stamp.
        self.assertTrue(self._entry('rung', 'diplomat', 3)['milestone']['same'])

    def test_one_accomplishment_one_row(self):
        self.assertEqual(len(self.got['entries']), len(HISTORY) - 2)

    def test_the_running_total_is_walked_back_from_the_rank(self):
        entries = self.got['entries']
        self.assertEqual(entries[0]['total'], self.payload['rank']['points'])
        for a, b in zip(entries, entries[1:]):
            self.assertEqual(b['total'], max(0, a['total'] - (a['points'] or 0)))
        # Merging moves points between rows, never in or out of the record.
        raw = sum(next(f for f in self.payload['feats'] if f['id'] == e['id'])['points'] if e['kind'] == 'feat'
                  else next(l for l in self.payload['ladders'] if l['id'] == e['id'])['tiers'][e['n'] - 1]['points']
                  for e in HISTORY if e['kind'] != 'prior')
        self.assertEqual(sum(e['points'] or 0 for e in entries), raw)

    def test_new_since_compares_the_servers_own_stamps(self):
        keys = {e['key']: e for e in self.got['entries']}
        fresh = [keys[k] for k in self.got['fresh']]
        self.assertEqual(sorted((e['kind'], e['id']) for e in fresh),
                         [('feat', 'night_owl'), ('rung', 'diplomat')])
        self.assertEqual(self.got['freshNone'], 0)
        # Within one day the two spellings of a stamp must compare as one:
        # raw, a space sorts before a T, and 09:00 read as older than 08:00.
        self.assertEqual(self.got['freshSameDay'], [['rung', 'diplomat']])
        self.assertEqual(self.got['summary']['rungs'], 1)
        self.assertEqual(self.got['summary']['feats'], 1)
        self.assertEqual(self.got['newest'], '2026-10-08T09:00:00')

    def test_dates_come_off_the_record_and_the_marker(self):
        self.assertEqual(self.got['dateEarned'], {'at': '2026-10-02T10:00:00'})
        self.assertEqual(self.got['dateBefore'], {'before': '2026-10-01T10:00:00'})
        self.assertIsNone(self.got['dateLocked'])

    def test_closest_is_the_nearest_ladders_with_nothing_pinned(self):
        rows = self.got['closestNone']
        open_ = sorted((l for l in self.payload['ladders'] if not l['maxed']), key=lambda l: -l['pct'])
        self.assertEqual([r['id'] for r in rows], [l['id'] for l in open_[:3]])
        self.assertFalse(any(r['pinned'] for r in rows))

    def test_pins_lead_and_what_cannot_be_chased_is_skipped(self):
        rows = self.got['closestPins']
        # A milestone, an earned feat and a ladder that doesn't exist are not
        # rows; the two that are lead, in pin order, and one ladder fills to 3.
        self.assertEqual([(r['key'], r['pinned']) for r in rows[:2]],
                         [('feat:fifteen_kills', True), ('ladder:hoard', True)])
        self.assertEqual(len(rows), 3)
        self.assertFalse(rows[2]['pinned'])
        self.assertEqual(rows[0]['readout'], '7 / 15')

    def test_three_pins_or_more_and_the_list_is_yours(self):
        rows = self.got['closestFull']
        self.assertEqual([r['key'] for r in rows], self.full)
        self.assertTrue(all(r['pinned'] for r in rows))

    def test_a_full_list_refuses_a_sixth_and_unpins_freely(self):
        self.assertEqual(self.got['toggleFull'], self.full)
        self.assertEqual(self.got['toggleOff'], self.full[1:])
        self.assertFalse(self.got['maxedPinnable'])

    def test_the_grid_shows_no_milestone_and_no_hidden_feat(self):
        feats = {f['id']: f for f in self.payload['feats']}
        for fid in self.got['shown']:
            self.assertNotIn('rung', feats[fid])
            self.assertFalse(feats[fid].get('hidden') and not feats[fid]['earned'])
        self.assertNotIn('first_contact', self.got['pinnable'])
        self.assertNotIn('night_owl', self.got['pinnable'])  # earned
        for fid in rounds.HIDDEN_FEATS:
            self.assertNotIn(fid, self.got['shown'])

    def test_storage_that_throws_or_holds_junk_reads_as_empty(self):
        pins_t, pins_n, pins_obj, pins_mixed, seen_t, seen_junk, seen_ok = self.got['reads']
        self.assertEqual((pins_t, pins_n, pins_obj, pins_mixed), ([], [], [], ['ladder:hoard']))
        self.assertEqual((seen_t, seen_junk), (None, None))
        self.assertEqual(seen_ok, {'at': '2026-10-01T00:00:00'})
        self.assertEqual(self.got['writes'], 'ok')

    def test_singularise_touches_only_a_bare_one(self):
        self.assertEqual(self.got['singular'],
                         ['audit completed', 'swap complied with', 'spotless', 'audits completed', 'box'])


if __name__ == '__main__':
    unittest.main()
