"""Prune's Leaving Soon (PRUNE P21): the page's top candidates as a collection in Plex.

Plex is a fake that answers in Plex's own JSON shape and holds state (items,
collections, what's pinned), patched in for `requests` inside `watch._plex`, so
what's asserted is what Plex is left holding, and, where it matters, the order
of the calls that got it there. The titles' Plex keys come from the page job's
context, as the delete's check reads them (`test_prune_delete.py`).
"""

import json
import logging
import re
import time
from unittest.mock import patch
from urllib.parse import unquote

import pytest
import requests

import app
import prune
from db import db_get_meta, db_set_meta
from watch import _plex

NOW = int(time.time())
MOVIE = ['radarr-default', 'radarr', 9, None]
LONE = ['radarr-default', 'radarr', 11, None]
S1 = ['sonarr-default', 'sonarr', 4, 1]
S2 = ['sonarr-default', 'sonarr', 4, 2]
LOST = ['radarr-default', 'radarr', 12, None]       # Plex no longer has its item
KEPT = ['radarr-default', 'radarr', 13, None]       # the keep label
UNPLACED = ['radarr-default', 'radarr', 14, None]   # Plex never placed it
MID = 'srv1'
_URI = re.compile(r'^server://([^/]+)/com\.plexapp\.plugins\.library/library/metadata/(.+)$')


class _Res:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError('no body')
        return self._body


class FakePlex:
    """Plex's library and collections, in Plex's shape: movies in section 1, a
    show and its seasons in section 2, and someone's own Leaving Soon."""

    RequestException = requests.RequestException

    def __init__(self):
        self.items = {'100': ('movie', 1), '110': ('movie', 1), '130': ('movie', 1),
                      '200': ('show', 2), '201': ('season', 2), '202': ('season', 2), '203': ('season', 2)}
        self.children = {'200': ['201', '202', '203']}
        self.index = {'201': 1, '202': 2, '203': 3}
        # Someone's own collection, named the same: never touched.
        self.cols = {'500': {'section': 1, 'type': 1, 'title': 'Leaving Soon', 'items': ['110'],
                             'summary': 'mine', 'pinned': False}}
        self.next = 900
        self.calls = []           # (method, path, params) of every call
        self.down = False
        self.no_pass = False
        self.fail = None          # (method, path) -> True to fail that call with a dropped connection

    # ── what the tests read ──
    def ours(self):
        return {k: c for k, c in self.cols.items() if k != '500'}

    def writes(self):
        return [c for c in self.calls if c[0] != 'get']

    # ── requests' four verbs ──
    def get(self, url, **kw):
        return self._answer('get', url, kw)

    def post(self, url, **kw):
        return self._answer('post', url, kw)

    def put(self, url, **kw):
        return self._answer('put', url, kw)

    def delete(self, url, **kw):
        return self._answer('delete', url, kw)

    def _answer(self, method, url, kw):
        assert url.startswith('http://plex/'), url
        assert kw['headers']['X-Plex-Token'] == 't'
        path, params = url[len('http://plex'):], dict(kw.get('params') or {})
        self.calls.append((method, path, params))
        if self.down or (self.fail and self.fail(method, path)):
            raise requests.ConnectionError('refused')
        return getattr(self, '_' + method)(unquote(path), params, kw['headers'])

    def _uri_keys(self, params):
        m = _URI.match(params['uri'])
        assert m and m.group(1) == MID, params['uri']
        return m.group(2).split(',')

    def _get(self, path, params, headers):
        if path == '/':
            return _Res(200, {'MediaContainer': {'machineIdentifier': MID}})
        m = re.fullmatch(r'/library/metadata/(\d+)/children', path)
        if m:
            if m.group(1) not in self.children:
                return _Res(404)
            # Plex puts the section on the container here, not on each season.
            return _Res(200, {'MediaContainer': {'librarySectionID': self.items[m.group(1)][1], 'Metadata': [
                {'ratingKey': k, 'type': 'season', 'index': self.index[k]} for k in self.children[m.group(1)]]}})
        m = re.fullmatch(r'/library/metadata/([\d,]+)', path)
        if m:
            keys = m.group(1).split(',')
            if any(k not in self.items for k in keys):
                return _Res(404)
            return _Res(200, {'MediaContainer': {'Metadata': [
                {'ratingKey': k, 'type': self.items[k][0], 'librarySectionID': self.items[k][1]} for k in keys]}})
        m = re.fullmatch(r'/library/collections/(\d+)/children', path)
        if m:
            c = self.cols.get(m.group(1))
            if c is None:
                return _Res(404)
            start = int(headers.get('X-Plex-Container-Start', 0))
            size = int(headers.get('X-Plex-Container-Size', 10 ** 6))
            rows = c['items'][start:start + size]
            return _Res(200, {'MediaContainer': {'totalSize': len(c['items']),
                                                 'Metadata': [{'ratingKey': k} for k in rows]}})
        raise AssertionError(f'GET {path}')

    def _post(self, path, params, headers):
        if path == '/library/collections':
            keys = self._uri_keys(params)
            section = int(params['sectionId'])
            assert params['smart'] == 0 and params['title'] == 'Leaving Soon'
            for k in keys:
                assert self.items[k][1] == section, 'an item of another library'
                assert _plex.COLLECTION_TYPE[self.items[k][0]] == params['type'], 'a collection is one type'
            key = str(self.next)
            self.next += 1
            self.cols[key] = {'section': section, 'type': params['type'], 'title': params['title'],
                              'items': list(keys), 'summary': None, 'pinned': False}
            return _Res(200, {'MediaContainer': {'Metadata': [{'ratingKey': key, 'type': 'collection'}]}})
        m = re.fullmatch(r'/hubs/sections/(\d+)/manage', path)
        if m:
            if self.no_pass:
                return _Res(403)
            c = self.cols[str(params['metadataItemId'])]
            assert c['section'] == int(m.group(1))
            assert params['promotedToOwnHome'] == params['promotedToSharedHome'] == 1
            c['pinned'] = True
            return _Res(200)
        raise AssertionError(f'POST {path}')

    def _put(self, path, params, headers):
        m = re.fullmatch(r'/library/collections/(\d+)/items', path)
        if m:
            c = self.cols.get(m.group(1))
            if c is None:
                return _Res(404)
            for k in self._uri_keys(params):
                assert self.items[k][1] == c['section']
                if k not in c['items']:
                    c['items'].append(k)
            return _Res(200, {'MediaContainer': {}})
        m = re.fullmatch(r'/library/sections/(\d+)/all', path)
        if m:
            assert params['type'] == 18 and params['summary.locked'] == 1
            c = self.cols[str(params['id'])]
            assert c['section'] == int(m.group(1))
            c['summary'] = params['summary.value']
            return _Res(200)
        raise AssertionError(f'PUT {path}')

    def _delete(self, path, params, headers):
        m = re.fullmatch(r'/library/collections/(\d+)/items/(\d+)', path)
        if m:
            c = self.cols.get(m.group(1))
            if c is None or m.group(2) not in c['items']:
                return _Res(404)
            c['items'].remove(m.group(2))
            if not c['items']:
                # Plex drops a collection the moment it holds nothing.
                del self.cols[m.group(1)]
            return _Res(200)
        m = re.fullmatch(r'/library/collections/(\d+)', path)
        if m:
            if self.cols.pop(m.group(1), None) is None:
                return _Res(404)
            return _Res(200)
        raise AssertionError(f'DELETE {path}')


CFG = {'PLEX_URL': 'http://plex', 'PLEX_TOKEN': 't', 'MEDIA_PATH': '/data/media'}


def _ctx():
    units = [MOVIE, S1, S2, LONE, LOST, KEPT, UNPLACED]
    group = [0, 1, 1, 2, 3, 4, 5]
    return {
        'units': [u + [100, 1, 0, 100, 0, None, g] for u, g in zip(units, group)],
        'groups': [[[0], [], 0], [[1, 2], [], 0], [[3], [], 0], [[4], [], 0], [[5], [], 0], [[6], [], 0]],
        'facts': [{'kept': None, 'in_plex': True}] * 5
                 + [{'kept': 'label', 'in_plex': True}, {'kept': None, 'in_plex': False}],
        'keys': [[('m', '100')], [('s', '200', 1), ('s', '200', None)], [('s', '200', 2), ('s', '200', None)],
                 [('m', '110')], [('m', '999')], [('m', '130')], []],
        'facts_at': NOW, 'new_since': NOW,
    }


@pytest.fixture
def plex():
    fake = FakePlex()
    db_set_meta(prune.IGNORED_KEY, [])
    db_set_meta(prune.HISTORY_KEY, [])     # another file's deletes would read as deleted here
    db_set_meta(prune.LEAVING_KEY, None)
    db_set_meta('audit_generation', {'id': '2020-01-01T00:05:00', 'started': '2020-01-01T00:00:00'})
    app._prune_job['job'] = {
        'key': app._prune_cache_key(CFG), 'state': 'done', 'ctx': _ctx(),
        'finished_at': time.monotonic(), 'phase': 'client', 'done': None, 'total': None, 'message': None,
        'result': {'status': 'success', 'enabled': True, 'generated_at': NOW, 'watch': {'ok': True}}}
    with patch('app.db_load_config', side_effect=lambda: dict(CFG)), \
            patch('app._is_local_client', return_value=True), \
            patch.object(_plex, 'requests', fake):
        yield fake
    app._prune_job['job'] = None
    db_set_meta(prune.LEAVING_KEY, None)


def _title(*units, title='A title'):
    return {'units': list(units), 'title': title, 'sub': ''}


def _post(*titles, size=20, generated_at=NOW, code=200):
    body = {'generated_at': generated_at, 'size': size, 'titles': list(titles)}
    res = app.app.test_client().post('/api/workflows/prune/leaving', json=body)
    assert res.status_code == code, res.get_json()
    return res.get_json()


def _clear(code=200):
    res = app.app.test_client().post('/api/workflows/prune/leaving', json={'titles': []})
    assert res.status_code == code, res.get_json()
    return res.get_json()


def _by_section(fake):
    return {c['section']: c for c in fake.ours().values()}


# ── Putting it in Plex ───────────────────────────────────────────────────────

def test_one_collection_per_library_described_and_on_home(plex):
    got = _post(_title(MOVIE), _title(S1, S2), _title(LONE))
    cols = _by_section(plex)
    assert set(cols) == {1, 2}
    assert (cols[1]['type'], cols[1]['items']) == (1, ['100', '110']), 'movies, in the page order'
    assert (cols[2]['type'], cols[2]['items']) == (3, ['201', '202']), "a show's seasons, never the show"
    for c in cols.values():
        assert (c['title'], c['summary'], c['pinned']) == ('Leaving Soon', prune.LEAVING_SUMMARY, True)
    state = got['leaving']
    assert [t['units'] for t in state['titles']] == [[MOVIE], [S1, S2], [LONE]]
    assert [t['plex'] for t in state['titles']] == [[['1', '100']], [['2', '201'], ['2', '202']], [['1', '110']]], \
        'what each title went in as, so a delete takes out exactly that'
    assert all(t['found'] and t['since'] == state['updated_at'] for t in state['titles'])
    assert {s: c['key'] for s, c in state['collections'].items()} == \
        {str(c['section']): k for k, c in plex.ours().items()}
    assert (got['added'], got['removed'], got['skipped']) == (4, 0, 0)
    assert state['size'] == 20 and state['problems'] == []
    assert app._prune_page_state(CFG)['leaving'] == state, 'the page reads what was stored'


def test_the_writes_are_plexs_own_calls(plex):
    _post(_title(MOVIE))
    key = next(iter(plex.ours()))
    assert plex.writes() == [
        ('post', '/library/collections', {'type': 1, 'title': 'Leaving Soon', 'smart': 0, 'sectionId': '1',
                                          'uri': f'server://{MID}/com.plexapp.plugins.library/library/metadata/100'}),
        ('put', '/library/sections/1/all', {'type': 18, 'id': key, 'summary.value': prune.LEAVING_SUMMARY,
                                            'summary.locked': 1}),
        ('post', '/hubs/sections/1/manage', {'metadataItemId': key, 'promotedToRecommended': 1,
                                             'promotedToOwnHome': 1, 'promotedToSharedHome': 1}),
    ]


def test_an_update_changes_only_what_moved(plex):
    first = _post(_title(MOVIE), _title(S1, S2), _title(LONE))
    movies = first['leaving']['collections']['1']['key']
    seasons = _by_section(plex)[2]
    plex.calls.clear()
    got = _post(_title(S1, S2))
    assert set(_by_section(plex)) == {2}, 'a library left with nothing is deleted, not kept empty'
    assert _by_section(plex)[2] is seasons and seasons['items'] == ['201', '202']
    assert plex.writes() == [('delete', f'/library/collections/{movies}', {})]
    assert set(got['leaving']['collections']) == {'2'}
    assert (got['added'], got['removed']) == (0, 2)
    plex.calls.clear()
    _post(_title(S1, S2))
    assert plex.writes() == [], 'nothing moved, nothing written'


def test_it_adds_before_it_takes_out(plex):
    """Swapping a collection's one title: taken out first, Plex would drop the
    empty collection and the add would 404."""
    _post(_title(MOVIE))
    key = next(iter(plex.ours()))
    plex.calls.clear()
    got = _post(_title(LONE))
    assert list(plex.ours()) == [key], 'the same collection, not a new one'
    assert plex.ours()[key]['items'] == ['110']
    assert [(m, p) for m, p, _ in plex.writes()] == [
        ('put', f'/library/collections/{key}/items'), ('delete', f'/library/collections/{key}/items/100')]
    assert (got['added'], got['removed']) == (1, 1)
    assert plex.ours()[key]['pinned'], 'pinned once, when made'


def test_a_title_that_stays_keeps_the_day_it_went_in(plex):
    _post(_title(MOVIE))
    state = db_get_meta(prune.LEAVING_KEY)
    state['titles'][0]['since'] = '2026-01-01T00:00:00'
    db_set_meta(prune.LEAVING_KEY, state)
    got = _post(_title(LONE), _title(MOVIE))
    since = {json.dumps(t['units']): t['since'] for t in got['leaving']['titles']}
    assert since[json.dumps([MOVIE])] == '2026-01-01T00:00:00'
    assert since[json.dumps([LONE])] == got['leaving']['updated_at']


def test_a_collection_deleted_in_plex_is_made_again(plex):
    _post(_title(MOVIE))
    old = next(iter(plex.ours()))
    del plex.cols[old]
    got = _post(_title(MOVIE))
    assert list(plex.ours()) != [old] and len(plex.ours()) == 1
    assert next(iter(plex.ours().values()))['items'] == ['100']
    assert got['leaving']['collections']['1']['key'] != old
    plex.cols.clear()
    plex.calls.clear()
    got = _post(_title(S1, S2))
    assert set(got['leaving']['collections']) == {'2'}, 'one Plex lost is forgotten, not kept as in Plex'
    assert not any(m == 'delete' for m, _p, _ in plex.calls)


def test_a_collection_someone_else_made_is_never_touched(plex):
    mine = json.dumps(plex.cols['500'])
    _post(_title(MOVIE), _title(LONE))
    _post(_title(LONE))
    _clear()
    assert json.dumps(plex.cols['500']) == mine
    assert not any('/500' in p for _m, p, _ in plex.calls), 'found by its key, never by its name'


def test_take_out_of_plex_deletes_ours_and_keeps_the_size(plex):
    _post(_title(MOVIE), _title(S1, S2), size=50)
    got = _clear()
    assert plex.ours() == {}
    assert got['leaving']['collections'] == {} and got['leaving']['titles'] == []
    assert got['leaving']['size'] == 50, 'a clear says no size and keeps the pick'


# ── When Plex says no ────────────────────────────────────────────────────────

def test_without_plex_pass_it_is_made_but_not_on_home(plex):
    plex.no_pass = True
    got = _post(_title(MOVIE))
    assert len(plex.ours()) == 1
    col = got['leaving']['collections']['1']
    assert col['pinned'] is False
    assert len(got['leaving']['problems']) == 1 and 'Plex Pass' in got['leaving']['problems'][0]
    plex.calls.clear()
    _post(_title(MOVIE), _title(LONE))
    assert not any(p.startswith('/hubs/') for _m, p, _ in plex.calls), 'pinned only when made'


def test_plex_down_changes_nothing(plex):
    plex.down = True
    got = _post(_title(MOVIE), code=502)
    assert got['code'] == 'plex'
    assert db_get_meta(prune.LEAVING_KEY) is None, 'no state where there was none'
    plex.down = False
    _post(_title(MOVIE))
    before = db_get_meta(prune.LEAVING_KEY)
    plex.down = True
    _post(_title(LONE), code=502)
    assert db_get_meta(prune.LEAVING_KEY) == before, 'the last full update stands'


def test_a_failure_part_way_keeps_what_it_made(plex):
    made = []

    def second_create(method, path):
        if method == 'post' and path == '/library/collections':
            made.append(1)
            return len(made) == 2
        return False
    plex.fail = second_create
    _post(_title(MOVIE), _title(S1, S2), code=502)
    assert set(_by_section(plex)) == {1}
    stored = db_get_meta(prune.LEAVING_KEY)
    assert set(stored['collections']) == {'1'} and 'titles' not in stored
    plex.fail = None
    _post(_title(MOVIE), _title(S1, S2))
    assert set(_by_section(plex)) == {1, 2} and len(plex.ours()) == 2, 'the one it made is found, not made twice'


# ── What goes in ─────────────────────────────────────────────────────────────

def test_ignored_kept_and_unplaced_titles_are_left_out(plex):
    db_set_meta(prune.IGNORED_KEY, [{'id': 'x', 'at': '2026-12-01', 'units': [LONE], 'title': 'Lone', 'sub': ''}])
    got = _post(_title(MOVIE), _title(LONE), _title(KEPT), _title(UNPLACED))
    assert got['skipped'] == 3
    assert [t['units'] for t in got['leaving']['titles']] == [[MOVIE]]
    assert _by_section(plex)[1]['items'] == ['100']


def test_a_title_plex_no_longer_has_is_said_and_has_no_date(plex):
    got = _post(_title(LOST), _title(MOVIE))
    found = {json.dumps(t['units']): (t['found'], t['since']) for t in got['leaving']['titles']}
    assert found[json.dumps([LOST])] == (False, None)
    assert found[json.dumps([MOVIE])][0] is True, 'a batch that 404s is asked one key at a time'
    assert _by_section(plex)[1]['items'] == ['100']


def test_a_list_the_page_was_not_built_from_is_refused(plex):
    assert _post(_title(MOVIE), generated_at=NOW - 1, code=409)['code'] == 'stale'
    assert _post(_title(S1), code=409)['code'] == 'stale', 'half a row is another list'
    assert _post(_title(MOVIE, LONE), code=409)['code'] == 'stale'
    assert plex.calls == []


def test_it_refuses_what_it_cannot_do(plex):
    assert _post(*[_title(MOVIE)] * 101, code=400)['code'] == 'too_many'
    res = app.app.test_client().post('/api/workflows/prune/leaving', json={'generated_at': NOW})
    assert res.status_code == 400
    with patch('app.db_load_config', side_effect=lambda: {'PLEX_URL': ''}):
        _post(_title(MOVIE), code=400)
    assert app._prune_leaving_lock.acquire(blocking=False)
    try:
        assert _post(_title(MOVIE), code=409)['code'] == 'busy'
    finally:
        app._prune_leaving_lock.release()
    assert plex.calls == []


def test_the_log_names_no_title(plex, caplog):
    caplog.set_level(logging.INFO)
    _post(_title(MOVIE, title='A Private Film'), _title(LOST, title='Another Private Film'))
    plex.down = True
    _post(_title(MOVIE, title='A Private Film'), code=502)
    text = '\n'.join(r.getMessage() for r in caplog.records)
    assert 'Leaving Soon holds 1 title(s)' in text
    assert 'Private' not in text and 'http://plex' not in text and '/library/' not in text


# ── A delete takes its title out (P21 amendment 1) ───────────────────────────
# The delete's own tests (`test_prune_delete.py`) patch these calls; here they
# meet the fake Plex.

def _keys_of(*idx):
    return lambda: [_ctx()['keys'][i] for i in idx]


def test_a_deleted_title_leaves_its_collection(plex):
    _post(_title(MOVIE), _title(S1, S2), _title(LONE))
    plex.calls.clear()
    assert app._prune_leaving_drop(CFG, [MOVIE], _keys_of(0)) == 'Taken out of Leaving Soon in Plex.'
    assert _by_section(plex)[1]['items'] == ['110']
    assert [(m, p) for m, p, _ in plex.writes()] == [('delete', f"/library/collections/{_by_section_key(plex, 1)}/items/100")]
    state = db_get_meta(prune.LEAVING_KEY)
    assert [t['units'] for t in state['titles']] == [[S1, S2], [LONE]]
    assert state['collections']['1']['items'] == 1


def test_the_last_title_out_takes_its_collection_with_it(plex):
    _post(_title(MOVIE), _title(S1, S2))
    assert app._prune_leaving_drop(CFG, [S1, S2], _keys_of(1, 2)) == 'Taken out of Leaving Soon in Plex.'
    assert set(_by_section(plex)) == {1}, 'emptied, so gone (the fake drops it as Plex may)'
    assert set(db_get_meta(prune.LEAVING_KEY)['collections']) == {'1'}
    assert app._prune_leaving_drop(CFG, [MOVIE], _keys_of(0)) == 'Taken out of Leaving Soon in Plex.'
    assert plex.ours() == {} and db_get_meta(prune.LEAVING_KEY)['collections'] == {}
    assert '500' in plex.cols, 'never anyone else\'s'


def test_a_row_that_re_formed_is_left_to_the_next_update(plex):
    _post(_title(S1, S2))
    plex.calls.clear()
    assert app._prune_leaving_drop(CFG, [S1], _keys_of(1)) is None
    assert plex.calls == [] and len(db_get_meta(prune.LEAVING_KEY)['titles']) == 1


def test_a_delete_waits_for_an_update_then_leaves_it_to_the_next(plex):
    _post(_title(MOVIE))
    assert app._prune_leaving_lock.acquire(blocking=False)
    try:
        with patch('app._PRUNE_LEAVING_WAIT', 0.01):
            said = app._prune_leaving_drop(CFG, [MOVIE], _keys_of(0))
    finally:
        app._prune_leaving_lock.release()
    assert said == "It's still in Leaving Soon in Plex, which was being updated; the next update takes it out."
    assert _by_section(plex)[1]['items'] == ['100']


def test_an_update_skips_a_title_deleted_since_the_list(plex):
    db_set_meta(prune.HISTORY_KEY, [{'id': 'r', 'deleted_at': '2020-01-01T00:01:00', 'units': [MOVIE]}])
    try:
        got = _post(_title(MOVIE), _title(LONE))
    finally:
        db_set_meta(prune.HISTORY_KEY, [])
    assert got['skipped'] == 1 and [t['units'] for t in got['leaving']['titles']] == [[LONE]]
    assert _by_section(plex)[1]['items'] == ['110']


def _by_section_key(fake, section):
    return next(k for k, c in fake.ours().items() if c['section'] == section)


# ── Ignoring takes it out (P21 amendment 3) ──────────────────────────────────

SHOW = ['sonarr-default', 'sonarr', 4, None]       # the whole show, as *Ignore whole show* sends it


def _ignore(*units, title='T'):
    body = {'add': [{'units': us, 'title': title, 'sub': ''} for us in units]}
    res = app.app.test_client().post('/api/workflows/prune/ignore', json=body)
    assert res.status_code == 200, res.get_json()
    return res.get_json()


def test_an_ignored_title_leaves_its_collection(plex):
    _post(_title(MOVIE), _title(S1, S2), _title(LONE))
    plex.calls.clear()
    got = _ignore([MOVIE])
    assert [e['units'] for e in got['ignored']] == [[MOVIE]]
    assert (got['leaving_out'], got['leaving_note']) == (1, None)
    assert _by_section(plex)[1]['items'] == ['110']
    assert [(m, p) for m, p, _ in plex.writes()] == \
        [('delete', f"/library/collections/{_by_section_key(plex, 1)}/items/100")], 'nothing else changes'
    assert [t['units'] for t in got['leaving']['titles']] == [[S1, S2], [LONE]]
    assert got['leaving'] == db_get_meta(prune.LEAVING_KEY), 'the page gets the stored state'


def test_one_ignored_season_takes_its_pack_and_a_show_every_season(plex):
    _post(_title(MOVIE), _title(S1, S2))
    got = _ignore([S1])
    assert got['leaving_out'] == 1 and set(_by_section(plex)) == {1}, \
        "the pack's row goes whole, and its emptied collection with it"
    assert set(got['leaving']['collections']) == {'1'}
    db_set_meta(prune.IGNORED_KEY, [])
    _post(_title(MOVIE), _title(S1, S2))
    got = _ignore([SHOW])
    assert got['leaving_out'] == 1 and set(_by_section(plex)) == {1}
    assert [t['units'] for t in got['leaving']['titles']] == [[MOVIE]]


def test_ignoring_what_is_not_in_it_asks_plex_nothing(plex):
    _post(_title(MOVIE))
    plex.calls.clear()
    got = _ignore([LONE])
    assert plex.calls == [] and not {'leaving', 'leaving_out', 'leaving_note'} & set(got)
    res = app.app.test_client().post('/api/workflows/prune/ignore', json={'remove': [got['ignored'][0]['id']]})
    assert res.status_code == 200 and plex.calls == [], 'putting one back adds nothing to it'
    _ignore([MOVIE])
    plex.calls.clear()
    res = app.app.test_client().post('/api/workflows/prune/ignore',
                                     json={'remove': [e['id'] for e in db_get_meta(prune.IGNORED_KEY)]})
    assert res.status_code == 200 and plex.calls == [] and _by_section(plex) == {}


def test_plex_down_keeps_the_ignore_and_leaves_it_to_update(plex, caplog):
    caplog.set_level(logging.INFO)
    _post(_title(MOVIE), _title(LONE))
    plex.down = True
    got = _ignore([MOVIE], title='A Private Film')
    plex.down = False
    assert [e['units'] for e in got['ignored']] == [[MOVIE]], 'the ignore is saved whatever Plex says'
    assert got['leaving_out'] == 0 and 'Update in Plex' in got['leaving_note']
    assert [t['units'] for t in db_get_meta(prune.LEAVING_KEY)['titles']] == [[MOVIE], [LONE]], \
        'still listed, so the page shows it moved and offers Update'
    text = '\n'.join(r.getMessage() for r in caplog.records)
    assert "weren't taken out of Leaving Soon" in text and 'Private' not in text and 'http://plex' not in text
    _post(_title(LONE))
    assert _by_section(plex)[1]['items'] == ['110'], 'Update lets it go'


def test_an_ignore_waits_for_an_update_then_leaves_it_to_update(plex):
    _post(_title(MOVIE))
    assert app._prune_leaving_lock.acquire(blocking=False)
    try:
        with patch('app._PRUNE_LEAVING_WAIT', 0.01):
            got = _ignore([MOVIE])
    finally:
        app._prune_leaving_lock.release()
    assert got['ignored'] and got['leaving_out'] == 0 and 'being updated' in got['leaving_note']
    assert _by_section(plex)[1]['items'] == ['100']


def test_an_error_never_undoes_an_ignore(plex):
    _post(_title(MOVIE))
    with patch('app._prune_leaving_take_out', side_effect=RuntimeError('boom')):
        got = _ignore([MOVIE])
    assert 'may still be in Leaving Soon' in got['leaving_note']
    assert [e['units'] for e in db_get_meta(prune.IGNORED_KEY)] == [[MOVIE]]


def test_an_ignored_title_stored_before_its_items_were_kept_is_found_in_plex(plex):
    _post(_title(MOVIE), _title(LONE))
    state = db_get_meta(prune.LEAVING_KEY)
    for t in state['titles']:
        t.pop('plex')
    db_set_meta(prune.LEAVING_KEY, state)
    got = _ignore([MOVIE])
    assert got['leaving_out'] == 1 and _by_section(plex)[1]['items'] == ['110'], "found by the page job's keys"


def test_without_plex_set_up_an_ignore_asks_nothing(plex):
    _post(_title(MOVIE))
    plex.calls.clear()
    with patch('app.db_load_config', side_effect=lambda: {'PLEX_URL': ''}):
        got = _ignore([MOVIE])
    assert plex.calls == [] and 'leaving' not in got


# ── The rules, alone ─────────────────────────────────────────────────────────

def test_which_stored_titles_a_delete_takes_out():
    titles = [{'units': [MOVIE]}, {'units': [S1, S2]}, {'units': [LONE]}, {'units': []}]
    out, kept = prune.leaving_split(titles, [MOVIE, S1])
    assert out == [{'units': [MOVIE]}]
    assert kept == [{'units': [S1, S2]}, {'units': [LONE]}, {'units': []}], 'half a row, and an empty one, stay'
    assert prune.leaving_split(titles, [S2, S1])[0] == [{'units': [S1, S2]}]
    assert prune.leaving_split(None, [MOVIE]) == ([], [])


def test_which_stored_titles_an_ignore_takes_out():
    titles = [{'units': [MOVIE]}, {'units': [S1, S2]}, {'units': [LONE]}, {'units': []}]
    entry = lambda *us: {'units': list(us)}     # noqa: E731
    assert prune.leaving_ignored(titles, [entry(S1)])[0] == [{'units': [S1, S2]}], 'one season takes its pack'
    assert prune.leaving_ignored(titles, [entry(['sonarr-default', 'sonarr', 4, None])])[0] == [{'units': [S1, S2]}], \
        'a show takes every season'
    assert prune.leaving_ignored(titles, [entry(['sonarr-default', 'sonarr', 4, 3])])[0] == [], 'another season, nothing'
    assert prune.leaving_ignored(titles, [entry(['radarr-other', 'radarr', 9, None])])[0] == [], 'another Radarr, nothing'
    out, kept = prune.leaving_ignored(titles, [entry(MOVIE), entry(LONE)])
    assert out == [{'units': [MOVIE]}, {'units': [LONE]}] and kept == [{'units': [S1, S2]}, {'units': []}]
    assert prune.leaving_ignored(None, [entry(MOVIE)]) == ([], [])
    assert prune.leaving_ignored(titles, []) == ([], titles)

def test_what_a_title_is_in_plex():
    keys = [[('m', '1'), ('m', '1')], [('s', '7', 2), ('s', '7', None)], [('s', '7', 2), ('s', '7', 1)], []]
    assert prune.leaving_wanted(keys) == (['1'], [('7', 2), ('7', 1)])


def test_what_to_change():
    want = {'1': ('movie', ['a', 'b'])}
    assert prune.leaving_changes(want, {}, {}) == [('create', '1', 'movie', ['a', 'b'])]
    mine = {'1': {'key': 'k', 'kind': 'movie'}}
    assert prune.leaving_changes(want, mine, {'1': ['a', 'b']}) == []
    assert prune.leaving_changes(want, mine, {'1': ['b', 'c']}) == [('update', '1', 'k', ['a'], ['c'])]
    assert prune.leaving_changes(want, mine, {'1': None}) == [('create', '1', 'movie', ['a', 'b'])], \
        'one Plex lost is made again'
    assert prune.leaving_changes({}, mine, {'1': ['a']}) == [('delete', '1', 'k')]
    assert prune.leaving_changes({}, mine, {'1': None}) == [], 'already gone'
    assert prune.leaving_changes({'1': ('season', ['s'])}, mine, {'1': ['a']}) == \
        [('delete', '1', 'k'), ('create', '1', 'season', ['s'])], 'a collection holds one type'


def test_the_day_a_title_went_in():
    prev = [{'units': [MOVIE], 'since': '2026-01-02'}, {'units': [MOVIE, LONE], 'since': '2026-01-01'},
            {'units': [S1], 'since': '2026-01-01', 'found': False}]
    got = prune.leaving_entries(prev, [{'units': [MOVIE], 'found': True}, {'units': [S1, S2], 'found': True},
                                       {'units': [LONE], 'found': False}], 'now')
    assert [t['since'] for t in got] == ['2026-01-01', 'now', None]


def test_more_than_a_batch_is_made_in_batches(plex):
    plex.items.update({str(1000 + i): ('movie', 1) for i in range(150)})
    keys = [str(1000 + i) for i in range(150)]
    key = _plex.collection_create(CFG, MID, '1', 'movie', 'Leaving Soon', keys)
    assert plex.cols[key]['items'] == keys
    assert [(m, p) for m, p, _ in plex.writes()] == [('post', '/library/collections'),
                                                    ('put', f'/library/collections/{key}/items')]
    assert _plex.collection_items(CFG, key) == keys
