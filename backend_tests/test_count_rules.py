"""The sidebar badges between scans, and noticing that a scan ended
(`frontend/src/countRules.js`), run under node against what the audit and
Cleanup's own route count.

A badge is the last audit's count less the rows that have left the page since,
so what matters is that a page's row key and the count's are one thing: a key
that isn't in the count would take off a row that's still there. A machine
without node skips; CI fails.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import app
import audit
import sources

RULES = Path(__file__).resolve().parents[1] / 'frontend/src/countRules.js'
SCRIPT = """
import fs from 'node:fs'
const r = await import(process.argv[1])
const { op, args } = JSON.parse(fs.readFileSync(0, 'utf8'))
const gone = steps => steps.reduce((g, rows) => r.withGone(g, rows), r.NONE_GONE)
const ops = {
  triage:  ({ details, steps }) => [r.triageRowCount(details, gone(steps)), r.deadSeedCount(details, gone(steps))],
  cleanup: ({ details, steps }) => r.cleanupRowCount(details, gone(steps)),
  totals:  ({ groups }) => r.cleanupTotals(groups),
  same:    ({ steps }) => { const g = gone(steps); return [r.withGone(g, steps[0]) === g, r.NONE_GONE.size] },
  // One poll after another, as App keeps them.
  polls:   ({ states }) => {
    let prev = { scanning: false, completedAt: null }
    return states.map(([is_scanning, at]) => {
      const s = { is_scanning, last_scan_completed_at: at }
      const ended = r.scanEnded(prev, s)
      prev = { scanning: is_scanning, completedAt: at }
      return ended
    })
  },
}
console.log(JSON.stringify(ops[op](args)))
"""


def _js(op, **args):
    node = shutil.which('node')
    if not node:
        if os.environ.get('CI'):
            raise AssertionError('node is needed to run the count rules and is on GitHub runners')
        pytest.skip('node is not installed')
    out = subprocess.run([node, '--input-type=module', '-e', SCRIPT, RULES.as_uri()],
                         input=json.dumps({'op': op, 'args': args}),
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _rec(path, h, instance=1, **kw):
    return {'path': path, 'hash': h * 40, 'instance_id': instance, 'size': 1, 'status': 'Seeding',
            'imported': False, 'tracker_health': 'working', 'excluded': False, **kw}


def _key(h, instance=1):
    return sources.registration_key(instance, h * 40)


# A two-file torrent not imported, the same torrent on a second instance, a dead
# seed, and a dead registration riding a healthy imported one.
RECORDS = [
    _rec('movies/A/a.mkv', 'a'), _rec('movies/A/b.mkv', 'a'),
    _rec('cross/A/a.mkv', 'a', instance=2),
    _rec('tv/B.mkv', 'b', imported=True, tracker_health='unregistered'),
    _rec('tv/C.mkv', 'c', imported=True, dead_siblings=[{'hash': 'd' * 40, 'instance_id': 1}]),
]
DETAILS = {'triage_counts': audit.count_triage_items(RECORDS)}


def test_the_badge_drops_with_each_row():
    assert _js('triage', details=DETAILS, steps=[]) == [4, 1]
    assert _js('triage', details=DETAILS, steps=[[[_key('a'), False]]]) == [3, 1]
    assert _js('triage', details=DETAILS, steps=[[[_key('b'), True]]]) == [3, 0]
    every = [[_key('a'), False], [_key('a', 2), False], [_key('b'), True], [_key('d'), False]]
    assert _js('triage', details=DETAILS, steps=[every]) == [0, 0]


def test_a_row_found_gone_on_every_visit_is_taken_off_once():
    row = [[_key('a'), False]]
    assert _js('triage', details=DETAILS, steps=[row, row, row]) == [3, 1]
    # The same Map, so the app has nothing to draw again; and the shared empty
    # one is never written to.
    assert _js('same', steps=[row]) == [True, 0]


def test_a_count_not_in_rows_and_one_not_there_yet():
    """The per-file sum isn't in rows, so nothing comes off it; below zero never shows."""
    row = [[_key('a'), False]]
    assert _js('triage', details={'not_imported_count': 5, 'dead_seed_count': 2}, steps=[row]) == [7, 2]
    assert _js('triage', details=None, steps=[row]) == [0, 0]
    empty = {'triage_counts': {'total': 0, 'dead_seeds': 0}}
    assert _js('triage', details=empty, steps=[[[_key('b'), True]]]) == [0, 0]
    assert _js('cleanup', details={'orphaned_torrent_count': 3, 'leftover_count': 1},
               steps=[[['x.mkv', False], ['y.mkv', False]]]) == 2


def test_a_scan_no_poll_saw_running_is_still_noticed():
    """A 2-second scan between two 5-second polls. Seeing it run was the only
    way it was noticed, so the badge and every open page kept the scan before."""
    assert _js('polls', states=[[False, 100.0], [False, 100.0], [False, 105.0], [False, 105.0]]) == [
        False, False, True, False]


def test_one_scan_ends_once_and_a_restart_is_not_a_scan():
    assert _js('polls', states=[[False, 100.0], [True, 100.0], [False, 105.0], [False, 105.0]]) == [
        False, False, True, False]
    # The first poll has nothing to be compared with, and a restarted server
    # says 0 until its own first scan ends.
    assert _js('polls', states=[[False, 100.0], [False, 0.0], [False, 0.0], [False, 130.0]]) == [
        False, False, False, True]


def test_cleanups_boxes_are_the_routes_own_sums():
    """Before anything is excluded the page's sums are the report's, for every state."""
    def orphan(path, **kw):
        return {'path': path, 'size': 7, 'status': 'Orphaned', 'excluded': False, 'nlink': 1, **kw}
    records = [
        orphan('movies/One/a.mkv'),
        orphan('movies/One/b.mkv', torrent_paths=['movies/One/b.mkv', 'cross/One/b.mkv'], nlink=2),
        orphan('movies/Two/a.mkv', nlink=3),
        orphan('movies/Two/l.mkv', leftover=True, nlink=2),
        orphan('movies/Three/a.mkv', unverified=True),
    ]
    with patch.object(app, '_cleanup_records', return_value=(records, 0)):
        body = app.app.test_client().get('/api/workflows/cleanup').get_json()
    assert body['unverified']['count'] and body['only_copy']['count'] and body['keeps_copy']['count']
    got = _js('totals', groups=body['groups'])
    assert got == {k: body[k] for k in got}
    assert got['only_copy']['size'] == body['freeable_size']
    assert _js('totals', groups=body['groups'][:1])['file_count'] == len(body['groups'][0]['files'])


# ── what a removal made on another page took off Triage ──

def _gone(regs, records=RECORDS, has=True):
    with patch.object(app, 'db_has_file_results', return_value=has), \
         patch.object(app, 'db_load_file_results', return_value=records):
        return app._triage_rows_gone(regs)


def test_only_what_triage_counts_is_reported():
    assert _gone([_key('b'), _key('c'), _key('e')]) == [[_key('b'), True]]
    assert _gone([_key('a'), _key('d')]) == [[_key('a'), False], [_key('d'), False]]
    assert _gone([]) == [] and _gone([_key('b')], has=False) == []


def test_a_row_that_cannot_be_read_leaves_the_badge_to_the_scan():
    with patch.object(app, 'db_read_snapshot', side_effect=OSError('locked')):
        assert app._triage_rows_gone([_key('b')]) == []
