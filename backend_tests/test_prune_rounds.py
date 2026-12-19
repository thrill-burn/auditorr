"""Prune's deletes on Rounds, counted at the scan as well as at the delete (PRUNE P22).

Prune deleted titles before it was on Rounds, and its own record says which, so
the first scan or delete after the upgrade counts them once (`rounds.seed_prune`).
This runs the real `run_audit_process` (`test_publish_atomicity`'s harness);
the delete's half is `test_prune_delete.py`'s.
"""

import prune
from backend_tests.test_publish_atomicity import real_db, run_scan
from db import db_get_meta, db_set_meta


def _record(status, rid):
    return {'id': rid, 'status': status, 'units': [['sonarr-default', 'sonarr', 4, 1]],
            'at': '2026-12-01T10:00:00', 'deleted_at': '2026-12-01T10:05:00'}


def test_a_scan_counts_prunes_past_deletes_once(tmp_path):
    with real_db(tmp_path):
        run_scan(tmp_path, torrents=3)
        assert 'pruned' not in db_get_meta('ns_progress')
        db_set_meta(prune.HISTORY_KEY, [_record('done', 'a'), _record('partial', 'b'),
                                        _record('done', 'c')])
        run_scan(tmp_path, torrents=3)
        p = db_get_meta('ns_progress')
        assert (p['pruned'], p['prune_max'], p['last_prune_at']) == (2, 1, '2026-12-01T10:05:00')
        db_set_meta(prune.HISTORY_KEY, [_record('done', 'd')] + db_get_meta(prune.HISTORY_KEY))
        run_scan(tmp_path, torrents=3)
        assert db_get_meta('ns_progress')['pruned'] == 2, 'seeded once; a delete counts itself'


def test_a_first_scan_is_not_read_as_an_install_from_before_the_record(tmp_path):
    """A seeded progress on a fresh install would read as one that predates the
    achievement timeline, and open its record with a marker of earlier prizes."""
    with real_db(tmp_path):
        db_set_meta(prune.HISTORY_KEY, [_record('done', 'a')])
        run_scan(tmp_path, torrents=3)
        p = db_get_meta('ns_progress')
        assert not any(e.get('kind') == 'prior' for e in p.get('history') or [])
        run_scan(tmp_path, torrents=3)
        assert db_get_meta('ns_progress')['pruned'] == 1
