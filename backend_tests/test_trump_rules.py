"""Trumped's page rules (`frontend/src/components/workflows/trumpRules.js`), run
under node against the answers the routes' own rankers write (TR31).

One click runs every search, so these rules are what is left between a pasted PM
and a removal with files: when the page may go on without asking, and what its
last button does. The cases read `rank_trumped_candidates` and
`trump_replacements_held` rather than hand-written rows, because what matters is
that the two agree on `exact`. A machine without node skips; CI fails.
"""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from arr import rank_trumped_candidates, trump_replacements_held

RULES = Path(__file__).resolve().parents[1] / 'frontend/src/components/workflows/trumpRules.js'
SCRIPT = """
import fs from 'node:fs'
const r = await import(process.argv[1])
const { picks, actions, outside, absent } = JSON.parse(fs.readFileSync(0, 'utf8'))
const undecided = v => (v === undefined ? 'undecided' : v)
console.log(JSON.stringify({
  picks: Object.fromEntries(Object.entries(picks).map(([k, { picks, held }]) => {
    const start = r.startSelection(picks, held)
    return [k, { states: picks.map(p => r.pickState(p, held)), start: start.map(undecided),
                 asks: r.needsChoice(picks, held), decided: r.allDecided(start), seeds: r.seedsOf(start) }]
  })),
  actions: Object.fromEntries(Object.entries(actions).map(([k, a]) =>
    [k, r.swapAction({ ...a, choice: a.choice === 'undecided' ? undefined : a.choice })])),
  outside: r.sameNameOutside(outside.picks, outside.torrents).map(t => t.reg),
  absent: absent.map(a => r.pmTrackerAbsent(a.torrents, a.indexer)),
}))
"""

PM = 'Arvel (API) (Prowlarr)'
OLD = 'Late Summer 1991 1080p BluRay DD+ 5.1 x264-GRP'
NEW = 'Late Summer 1991 REPACK 1080p BluRay DD+ 5.1 x264-GRP'


def _find(names, olds=(OLD,), new=NEW):
    """Phase 1's answer for a client holding `names` ([(name, tracker)])."""
    rows = [{'reg': f'r{i}', 'hash': f'r{i}', 'name': n, 'tracker': t, 'size': 1}
            for i, (n, t) in enumerate(names)]
    picks = []
    for title in olds:
        auto, cands = rank_trumped_candidates(rows, title, PM, new)
        picks.append({'title': title, 'auto': auto['reg'] if auto else None, 'candidates': cands})
    return {'picks': picks, 'held': trump_replacements_held(rows, new, olds, PM)}


PICKS = {
    'exact': _find([(OLD, 'arvel.test')]),
    'spelling': _find([('Late.Summer.1991.1080p.BluRay.DDP5.1.x264-GRP', 'arvel.test')]),
    # The trumped release is gone and another encode of the film is seeding.
    'other_encode': _find([('Late.Summer.1991.1080p.BluRay.DDP5.1.x264-ELSE', 'arvel.test')]),
    'repack_of_it': _find([(OLD.replace('1080p', 'PROPER 1080p'), 'arvel.test')]),
    'empty': _find([('Something Else 2004 DVDRip', 'arvel.test')]),
    'only_the_replacement': _find([(NEW, 'arvel.test')]),
    'both': _find([(NEW, 'arvel.test'), (OLD, 'arvel.test')]),
    # Two episodes and a pack: one held, one not in the client.
    'pack': _find([('Show S01E01 1080p WEB-DL-GRP', 'arvel.test')],
                  olds=('Show S01E01 1080p WEB-DL-GRP', 'Show S01E02 1080p WEB-DL-GRP'),
                  new='Show S01 1080p WEB-DL-GRP'),
}
T = [{'reg': 'a', 'tracker': 'arvel.test', 'pm_tracker': True}]
REL = {'guid': 'g'}
ACTIONS = {
    'swap': {'torrents': T, 'canDelete': True, 'choice': REL},
    'undecided': {'torrents': T, 'canDelete': True, 'choice': 'undecided'},
    'declined': {'torrents': T, 'canDelete': True, 'choice': None},
    'no_permission': {'torrents': T, 'canDelete': False, 'choice': REL},
    'nothing_held': {'torrents': [], 'canDelete': True, 'choice': REL},
    'nothing_at_all': {'torrents': [], 'canDelete': True, 'choice': None},
    'partial': {'torrents': T, 'canDelete': True, 'choice': REL, 'partial': True},
    'partial_acked': {'torrents': T, 'canDelete': True, 'choice': REL, 'partial': True, 'ackPartial': True},
    'shares_files': {'torrents': T + [{'reg': 'n', 'replacement': True}], 'canDelete': True, 'choice': None},
}


class TrumpRulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = shutil.which('node')
        if not node:
            if os.environ.get('CI'):
                raise AssertionError('node is needed to run the Trumped rules and is on GitHub runners')
            raise unittest.SkipTest('node is not installed')
        elsewhere = _find([(OLD, 'arvel.test'), (OLD, 'bramble.test'), (NEW, 'arvel.test')])
        out = subprocess.run(
            [node, '--input-type=module', '-e', SCRIPT, RULES.as_uri()],
            input=json.dumps({
                'picks': PICKS, 'actions': ACTIONS,
                'outside': {'picks': elsewhere['picks'], 'torrents': [{'reg': 'r0'}]},
                'absent': [{'torrents': T, 'indexer': PM},
                           {'torrents': [{'tracker': 'bramble.test'}], 'indexer': PM},
                           {'torrents': [{'tracker': 'bramble.test'}, {'tracker': ''}], 'indexer': PM},
                           {'torrents': [{'tracker': 'bramble.test'}], 'indexer': ''},
                           {'torrents': [], 'indexer': PM}],
            }), capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise AssertionError(out.stderr)
        cls.got = json.loads(out.stdout.strip().splitlines()[-1])

    def test_only_the_pms_own_name_goes_on_without_asking(self):
        for case in ('exact', 'spelling', 'both'):
            got = self.got['picks'][case]
            self.assertEqual((got['states'], got['asks']), (['exact'], False), case)
        self.assertEqual(self.got['picks']['both']['seeds'], ['r1'], 'never the replacement')

    def test_another_release_of_the_title_is_suggested_and_asked_about(self):
        for case in ('other_encode', 'repack_of_it'):
            got = self.got['picks'][case]
            self.assertEqual((got['states'], got['asks'], got['start']), (['choose'], True, ['r0']), case)

    def test_a_release_not_in_the_client_stops_nothing(self):
        for case in ('empty', 'only_the_replacement'):
            got = self.got['picks'][case]
            self.assertEqual((got['states'], got['asks'], got['seeds']), (['missing'], False, []), case)
        pack = self.got['picks']['pack']
        self.assertEqual((pack['states'], pack['asks'], pack['seeds']), (['exact', 'missing'], False, ['r0']))

    def test_every_automatic_run_has_a_decided_selection(self):
        for case, got in self.got['picks'].items():
            if not got['asks']:
                self.assertTrue(got['decided'], case)

    def test_the_last_button(self):
        want = {'swap': (True, True, None), 'undecided': (False, True, 'release'), 'declined': (False, True, None),
                'no_permission': (True, False, None), 'nothing_held': (True, False, None),
                'nothing_at_all': (False, False, 'nothing'), 'partial': (True, True, 'partial'),
                'partial_acked': (True, True, None), 'shares_files': (False, False, 'nothing')}
        got = {k: (a['grab'], a['remove'], a['wait']) for k, a in self.got['actions'].items()}
        self.assertEqual(got, want)

    def test_an_exact_twin_with_its_own_files_is_named(self):
        self.assertEqual(self.got['outside'], ['r1'], 'the other tracker’s copy, and not the replacement')

    def test_the_pm_tracker_is_only_called_absent_when_every_torrent_names_one(self):
        self.assertEqual(self.got['absent'], [False, True, False, False, False])


if __name__ == '__main__':
    unittest.main()
