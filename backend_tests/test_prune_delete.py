"""Prune's ignore list, its check and its delete (PRUNE P18–P20).

The files are real, hardlinked under a temporary folder, and the arrs and the
client are fakes that hold state and delete what they're asked to, so what's
asserted is what's left on disk, in the arr and in the client, not which calls
were made. Plex is patched at `watch.in_use`; its own reading is tested in
`test_prune_page.py` against answers in Plex's shape.
"""

import copy
import io
import json
import logging
import os
import re
import threading
import time
import urllib.error
from unittest.mock import patch

import pytest

import app
import arr
import arr_prune
import prune
import sources
from db import db_get_meta, db_set_meta
from watch import _plex

NOW = int(time.time())
DAY = 86400
MOVIE = ['radarr-default', 'radarr', 9, None]
S1 = ['sonarr-default', 'sonarr', 4, 1]
S2 = ['sonarr-default', 'sonarr', 4, 2]
LONE = ['radarr-default', 'radarr', 11, None]
MOVIE_A, MOVIE_B, PACK = 'a' * 40, 'b' * 40, 'c' * 40


class World:
    """A movie seeding on two trackers, a two-season pack and a movie with no
    torrent, with the arrs and the client that hold them."""

    def __init__(self, base):
        self.base = base.as_posix()
        self.media, self.torrents = f'{self.base}/media', f'{self.base}/torrents'
        self.cfg = {
            'TORRENT_SOURCE': 'qbit', 'REMOTE_PATH': '/remote', 'LOCAL_PATH': self.torrents,
            'MEDIA_PATH': self.media, 'PLEX_URL': 'http://plex', 'PLEX_TOKEN': 't',
            'RADARR_URL': 'http://radarr', 'RADARR_API_KEY': 'k',
            'RADARR_EXTERNAL_URL': 'https://outside.example/radarr',
            'SONARR_URL': 'http://sonarr', 'SONARR_API_KEY': 'k',
            'ALLOW_LIBRARY_DELETE': True, 'ALLOW_CLIENT_DELETE': True,
            'PRUNE_TRACKER_RULES': {'a.example': {'min_seed_days': 30}},
        }
        self.events, self.asked = [], set()
        self.queue = []
        self.bin = ''
        self.fail = {}                # event name -> exception, raised instead of acting
        self.on = {}                  # event name -> called after it acts
        self.files = {}               # arr file id -> {path, owner, season}
        self.movies = {9: {'id': 9, 'title': 'Film', 'monitored': True},
                       11: {'id': 11, 'title': 'Lone', 'monitored': False}}
        self.series = {4: {'id': 4, 'title': 'Show', 'monitored': True, 'network': 'kept as it was',
                           'seasons': [{'seasonNumber': n, 'monitored': True} for n in (1, 2, 3)]}}
        self.episodes = {}
        self.listings = {MOVIE_A: [], MOVIE_B: [], PACK: []}
        self.rows = {}
        self._film()
        self._show()
        self._lone()
        self.use = {'playing': set(), 'watched': set()}
        self.report = {}
        self.gen = 1000
        self.ctx = {
            'units': [MOVIE + [1000, 1, 0, 1000, 0, None, 0], S1 + [600, 2, 0, 600, 0, None, 1],
                      S2 + [800, 2, 0, 800, 0, None, 1], LONE + [250, 1, 0, 0, 0, None, 2]],
            'groups': [[[0], [[MOVIE_A, 'a.example'], [MOVIE_B, 'b.example']], 5],
                       [[1, 2], [[PACK, 'a.example']], 0], [[3], [], 0]],
            'facts': [{'kept': None, 'in_plex': True} for _ in range(4)],
            'keys': [[('m', '100')], [('s', '200', 1), ('s', '200', None)],
                     [('s', '200', 2), ('s', '200', None)], [('m', '110')]],
            'facts_at': NOW, 'new_since': NOW - DAY,
        }

    # ── what's on disk ──
    def write(self, path, size):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(b'x' * size)
        return path

    def link(self, src, dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.link(src, dst)
        return dst

    def _torrent(self, h, name, save, files, **extra):
        self.listings[h] = [f'/remote/{save}/{f}' for f in files]
        self.rows[h] = {'hash': h, 'instance_id': None, 'instance_name': None, 'name': name,
                        'save_path': f'/remote/{save}', 'content_path': f'/remote/{save}/{name}',
                        'size': 1, 'state': 'uploading', 'progress': 1.0,
                        'completion_on': NOW - 400 * DAY, 'added_on': NOW - 400 * DAY,
                        'seeding_time': 400 * DAY, 'num_complete': 20, **extra}

    def _film(self):
        t = self.write(f'{self.torrents}/movies/Film.2001-GRP/Film.mkv', 1000)
        self.write(f'{self.torrents}/movies/Film.2001-GRP/Film.nfo', 5)
        m = self.link(t, f'{self.media}/movies/Film (2001)/Film.mkv')
        self.files[90] = {'path': m, 'owner': 9, 'season': None}
        for h in (MOVIE_A, MOVIE_B):
            self._torrent(h, 'Film.2001-GRP', 'movies', ['Film.2001-GRP/Film.mkv', 'Film.2001-GRP/Film.nfo'])

    def _show(self):
        names = []
        for n, (season, ep, size) in enumerate([(1, 1, 300), (1, 2, 300), (2, 1, 400), (2, 2, 400)]):
            name = f'Show.S01-S02-GRP/Show.S0{season}E0{ep}.mkv'
            names.append(name)
            t = self.write(f'{self.torrents}/tv/{name}', size)
            m = self.link(t, f'{self.media}/tv/Show/Season {season}/S0{season}E0{ep}.mkv')
            self.files[40 + n] = {'path': m, 'owner': 4, 'season': season}
            self.episodes[400 + n] = {'id': 400 + n, 'seasonNumber': season, 'episodeNumber': ep,
                                      'monitored': True, 'episodeFileId': 40 + n}
        # One nobody wanted, with no file, and one of a season that isn't Prune's.
        self.episodes[410] = {'id': 410, 'seasonNumber': 1, 'episodeNumber': 3, 'monitored': False,
                              'episodeFileId': 0}
        self.episodes[420] = {'id': 420, 'seasonNumber': 3, 'episodeNumber': 1, 'monitored': True,
                              'episodeFileId': 0}
        self._torrent(PACK, 'Show.S01-S02-GRP', 'tv', names)

    def _lone(self):
        m = self.write(f'{self.media}/movies/Lone (2010)/Lone.mkv', 250)
        self.files[110] = {'path': m, 'owner': 11, 'season': None}

    # ── the arrs ──
    def get(self, base_url, api_key, path, timeout=10):
        self.asked.add(base_url)
        if 'GET' in self.fail:
            raise self.fail['GET']
        radarr = 'radarr' in base_url
        m = re.fullmatch(r'/api/v3/(movie|series)/(\d+)', path)
        if m:
            item = (self.movies if radarr else self.series).get(int(m[2]))
            if item is None:
                raise _http(404)
            return copy.deepcopy(item)
        if path.startswith('/api/v3/moviefile?') or path.startswith('/api/v3/episodefile?'):
            owner = int(path.split('=')[1])
            # From its own database: it lists a file whose disk is away too.
            return [{'id': i, 'path': f['path'],
                     'size': os.path.getsize(f['path']) if os.path.exists(f['path']) else 1,
                     'movieId' if radarr else 'seriesId': owner, 'seasonNumber': f['season']}
                    for i, f in self.files.items()
                    if f['owner'] == owner and (f['season'] is None) == radarr]
        if path.startswith('/api/v3/episode?'):
            return [copy.deepcopy(e) for e in self.episodes.values()]
        if path.startswith('/api/v3/queue?'):
            return {'totalRecords': len(self.queue), 'records': list(self.queue)}
        if path == '/api/v3/config/mediamanagement':
            return {'recycleBin': self.bin, 'recycleBinCleanupDays': 7}
        raise AssertionError(path)

    def send(self, base_url, api_key, method, path, body=None, timeout=60):
        self.asked.add(base_url)
        event = {'/api/v3/movie/editor': 'monitor', '/api/v3/episode/monitor': 'episodes',
                 '/api/v3/moviefile/bulk': 'delete', '/api/v3/episodefile/bulk': 'delete',
                 '/api/v3/command': 'search'}.get(path, 'monitor')
        self.events.append((event, method, path, copy.deepcopy(body)))
        n = sum(1 for e in self.events if e[0] == event)
        for name in (event, f'{event}{n}'):
            if name in self.fail:
                raise self.fail[name]
        if path == '/api/v3/movie/editor':
            for i in body['movieIds']:
                self.movies[i]['monitored'] = body['monitored']
        elif path == '/api/v3/episode/monitor':
            for i in body['episodeIds']:
                self.episodes[i]['monitored'] = body['monitored']
        elif event == 'monitor':
            # Sonarr's UpdateSeries: a season whose flag moved sets its episodes.
            was = {s['seasonNumber']: s['monitored'] for s in self.series[4]['seasons']}
            for s in body['seasons']:
                if s['monitored'] != was[s['seasonNumber']]:
                    for e in self.episodes.values():
                        if e['seasonNumber'] == s['seasonNumber']:
                            e['monitored'] = s['monitored']
            self.series[4] = copy.deepcopy(body)
        elif event == 'delete':
            ids = body.get('movieFileIds') or body.get('episodeFileIds')
            assert ids, 'the arrs refuse an empty list'
            for i in ids:
                self.drop(i)
        self._after(event, n)

    def drop(self, file_id):
        f = self.files.pop(file_id)
        os.remove(f['path'])
        for e in self.episodes.values():
            if e['episodeFileId'] == file_id:
                e['episodeFileId'] = 0

    def _after(self, event, n=None):
        for name in (event, f'{event}{n}'):
            if name in self.on:
                self.on[name]()

    # ── the client ──
    def torrents_now(self, cfg):
        self.events.append(('list', None, None, None))
        if 'list' in self.fail:
            raise self.fail['list']
        return [dict(r) for r in self.rows.values()], dict(self.report)

    def listing(self, cfg, items):
        return {sources.registration_key(i.get('instance_id'), i['hash']):
                (None if self.listings[i['hash']] is None else list(self.listings[i['hash']]))
                for i in items}

    def remove(self, cfg, items, delete_files=False):
        self.events.append(('remove', None, None, [i['hash'] for i in items]))
        if 'remove' in self.fail:
            raise self.fail['remove']
        for i in items:
            self.rows.pop(i['hash'], None)
            for p in self.listings[i['hash']]:
                local = p.replace('/remote', self.torrents)
                if delete_files and os.path.exists(local):
                    os.remove(local)
        return len(items)

    # ── reading it back ──
    def happened(self, *names):
        return [e[0] for e in self.events if e[0] in names]

    def season(self, n):
        return next(s['monitored'] for s in self.series[4]['seasons'] if s['seasonNumber'] == n)

    def on_disk(self):
        return sorted(f for _d, _s, files in os.walk(self.base) for f in files)


def _http(code, message=None):
    body = io.BytesIO(json.dumps({'message': message}).encode() if message else b'')
    return urllib.error.HTTPError('http://arr', code, 'x', {}, body)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    db_set_meta(prune.IGNORED_KEY, [])
    db_set_meta(prune.HISTORY_KEY, [])
    db_set_meta(prune.LEAVING_KEY, None)
    db_set_meta('audit_generation', {'id': '2020-01-01T00:05:00', 'started': '2020-01-01T00:00:00'})
    app._prune_ops.clear()
    app._prune_job['job'] = {
        'key': app._prune_cache_key(w.cfg), 'state': 'done', 'ctx': w.ctx,
        'finished_at': time.monotonic(), 'phase': 'client', 'done': None, 'total': None, 'message': None,
        'result': {'status': 'success', 'enabled': True, 'generated_at': NOW, 'watch': {'ok': True}}}
    with patch('app.db_load_config', side_effect=lambda: dict(w.cfg)), \
            patch('app._is_local_client', return_value=True), \
            patch('arr._arr_get', side_effect=w.get), patch('arr_prune._send', side_effect=w.send), \
            patch('sources.list_torrents_detailed', side_effect=w.torrents_now), \
            patch('sources.fetch_torrent_file_paths', side_effect=w.listing), \
            patch('sources.remove_torrents', side_effect=w.remove), \
            patch('watch.in_use', side_effect=lambda cfg, since: w.use), \
            patch('app.time.sleep'), patch('app.nudge_watchdog') as nudge:
        w.nudge = nudge
        yield w
    app._prune_ops.clear()
    app._prune_job['job'] = None


def _post(path, body):
    return app.app.test_client().post(f'/api/workflows/prune/{path}', json=body)


def _finished(op_id):
    for _ in range(1000):
        op = app.app.test_client().get(f'/api/workflows/prune/op/{op_id}/status').get_json()['op']
        if op['state'] != 'running':
            return op
        threading.Event().wait(0.005)
    raise AssertionError('the operation never finished')


def _plan(*groups, last_seeders=1, **body):
    titles = [{'units': g, 'title': f'Title {g[0][2]}', 'sub': ''} for g in groups]
    res = _post('plan', {'generated_at': NOW, 'last_seeders': last_seeders, 'titles': titles, **body})
    assert res.status_code == 200, res.get_json()
    return _finished(res.get_json()['op']['id'])


def _delete(plan, op_id='op1'):
    res = _post('execute', {'plan_id': plan['id'], 'operation_id': op_id})
    assert res.status_code == 200, res.get_json()
    return _finished(op_id)


def _records():
    return db_get_meta(prune.HISTORY_KEY)


# ── The check ────────────────────────────────────────────────────────────────

def test_a_check_says_what_would_go_and_changes_nothing(world):
    before = world.on_disk()
    op = _plan([MOVIE], [S1, S2], [LONE])
    movie, show, lone = op['titles']
    assert [t['status'] for t in op['titles']] == ['ready'] * 3, op['titles']
    # The movie's bytes once though three paths hold them, and the nfo with them.
    assert (movie['now'], movie['later'], movie['held'], movie['extra']) == (1005, 0, 0, 5)
    assert movie['files'] == 1 and movie['torrents'] == 2
    assert movie['trackers'] == ['a.example', 'b.example'] and movie['arrs'] == ['Radarr']
    assert show['now'] == 1400 and show['files'] == 4 and show['torrents'] == 1
    assert lone['now'] == 250 and lone['torrents'] == 0
    assert world.on_disk() == before
    assert {e[0] for e in world.events} == {'list'}, 'a check only reads'


def test_the_page_is_sent_no_path_hash_or_file_id(world):
    op = _plan([MOVIE])
    text = json.dumps(op)
    assert MOVIE_A not in text and world.base not in text and 'Film.2001-GRP' not in text
    assert not any(k.startswith('_') for t in op['titles'] for k in t) and '_ctx' not in op


def test_a_recycling_bin_makes_the_space_come_later(world):
    world.bin = '/data/.bin'
    op = _plan([MOVIE])
    # The library's inode is in the bin; only the nfo, the torrent's own, goes now.
    assert (op['titles'][0]['now'], op['titles'][0]['later']) == (5, 1000)
    assert op['bins'] == [{'name': 'Radarr', 'on': True, 'days': 7}]


def test_a_bin_that_could_not_be_read_is_said_never_assumed_off(world):
    with patch('arr_prune.recycle_bin', return_value=None):
        assert _plan([MOVIE])['bins'] == [{'name': 'Radarr', 'on': None, 'days': 0}]


def test_a_link_outside_the_title_is_held_not_freed(world):
    world.link(world.files[40]['path'], f'{world.media}/extras/kept.mkv')
    t = _plan([S1, S2])['titles'][0]
    assert t['status'] == 'ready' and t['held'] == 300 and t['now'] == 1100


def _ignored(w):
    _post('ignore', {'add': [{'units': [S1], 'title': 'Show', 'sub': 'Season 1'}]})


REFUSALS = {
    'ignored': ([S1, S2], _ignored),
    'kept': ([MOVIE], lambda w: w.ctx['facts'][0].update(kept='tag')),
    'unknown': ([MOVIE], lambda w: w.ctx['facts'][0].update(in_plex=False)),
    'playing': ([MOVIE], lambda w: w.use['playing'].add(('m', '100'))),
    'watched': ([S1, S2], lambda w: w.use['watched'].add(('s', '200', 2))),
    'arr': ([MOVIE], lambda w: w.movies.pop(9)),
    'no_files': ([LONE], lambda w: w.drop(110)),
    'files_changed': ([LONE], lambda w: w.write(w.files[110]['path'], 251)),
    'queued': ([MOVIE], lambda w: w.queue.append({'id': 1, 'movieId': 9, 'status': 'downloading'})),
    'incomplete': ([MOVIE], lambda w: w.rows[MOVIE_B].update(progress=0.4)),
    'hnr': ([MOVIE], lambda w: w.rows[MOVIE_A].update(seeding_time=29 * DAY)),
    'seeders': ([MOVIE], lambda w: w.rows[MOVIE_B].update(num_complete=1)),
    'unchecked': ([MOVIE], lambda w: w.listings.update({MOVIE_B: None})),
    'frees_nothing': ([LONE], lambda w: w.link(w.files[110]['path'], f'{w.media}/other/Lone.mkv')),
}


@pytest.mark.parametrize('code', REFUSALS)
def test_a_title_is_refused_and_says_why(world, code):
    units, change = REFUSALS[code]
    change(world)
    t = _plan(units)['titles'][0]
    assert (t['status'], t['code']) == ('refused', code), t
    assert t['message'] and 'now' not in t
    # Refused in the check is refused in the delete: there's nothing to run.


def test_a_library_file_auditorr_cannot_read_refuses_and_the_rest_go_on(world):
    # The arr still lists it, where auditorr sees nothing: a wrong path mapping,
    # or a disk that isn't mounted.
    os.rename(world.files[110]['path'], world.files[110]['path'] + '.away')
    lone, movie = _plan([LONE], [MOVIE])['titles']
    assert (lone['status'], lone['code']) == ('refused', 'unchecked')
    assert "couldn't be read" in lone['message'] and movie['status'] == 'ready'


def test_a_season_plex_did_not_name_stands_for_the_whole_show(world):
    world.use['playing'].add(('s', '200', None))
    assert _plan([S1, S2])['titles'][0]['code'] == 'playing'


def test_a_seed_time_the_client_did_not_give_is_owed(world):
    world.rows[MOVIE_A]['seeding_time'] = None
    t = _plan([MOVIE])['titles'][0]
    assert t['code'] == 'hnr' and "didn't say" in t['message']


def test_a_new_torrent_on_the_files_refuses(world):
    """One added since the scan, at a path of its own choosing, so only its file
    list says it uses these files."""
    new = 'd' * 40
    world._torrent(new, 'Another.Name', 'elsewhere', ['x'], added_on=NOW)
    world.listings[new] = ['/remote/movies/Film.2001-GRP/Film.mkv']
    assert _plan([MOVIE])['titles'][0]['code'] == 'grew'
    # The scan knew an older one, and would have grouped it.
    world.rows[new]['added_on'] = NOW - 300 * DAY
    assert _plan([MOVIE])['titles'][0]['status'] == 'ready'


def test_a_new_torrent_seeding_out_of_the_library_folder_refuses(world):
    new = 'd' * 40
    world.cfg.update(REMOTE_PATH=world.base, LOCAL_PATH=world.base)
    for h in world.listings:
        world.listings[h] = [p.replace('/remote', world.torrents) for p in world.listings[h]]
        world.rows[h]['save_path'] = world.rows[h]['save_path'].replace('/remote', world.torrents)
        world.rows[h]['content_path'] = world.rows[h]['content_path'].replace('/remote', world.torrents)
    world._torrent(new, 'Lone', 'x', ['x'], added_on=NOW)
    world.listings[new] = [world.files[110]['path']]
    assert _plan([LONE])['titles'][0]['code'] == 'grew'


def test_torrents_already_gone_leave_only_the_library(world):
    world.rows.clear()
    # Their files are still there, and nothing here removes them: Cleanup's work.
    assert _plan([MOVIE])['titles'][0]['code'] == 'frees_nothing'
    for f in ('Film.mkv', 'Film.nfo'):
        os.remove(f'{world.torrents}/movies/Film.2001-GRP/{f}')
    t = _plan([MOVIE])['titles'][0]
    assert (t['status'], t['torrents'], t['now']) == ('ready', 0, 1000)


def test_the_last_seeders_number_is_the_page_s(world):
    world.rows[MOVIE_A]['num_complete'] = 3
    assert _plan([MOVIE])['titles'][0]['status'] == 'ready'
    assert _plan([MOVIE], last_seeders=3)['titles'][0]['code'] == 'seeders'


@pytest.mark.parametrize('change, code', [
    (lambda w: w.fail.update(list=sources.SourceConnectionError('down')), 'client_unavailable'),
    (lambda w: w.report.update(instances_failed=[{'name': 'x'}]), 'client_unavailable'),
])
def test_a_client_that_did_not_answer_stops_the_whole_check(world, change, code):
    change(world)
    op = _plan([MOVIE])
    assert (op['state'], op['code'], op['titles']) == ('error', code, [])


def test_a_plex_that_did_not_answer_stops_the_whole_check(world):
    with patch('watch.in_use', side_effect=_plex.PlexError("Plex didn't answer")):
        op = _plan([MOVIE])
    assert op['state'] == 'error' and op['code'] == 'plex_unavailable'


@pytest.mark.parametrize('body', [
    {'generated_at': NOW - 1},                                        # another list
    {'titles': [{'units': [['radarr-default', 'radarr', 77, None]]}]},        # not on it
    {'titles': [{'units': [S1]}]},                                    # half of a row
    {'titles': [{'units': 'x'}]},
])
def test_a_list_that_moved_on_is_read_again(world, body):
    res = _post('plan', {'generated_at': NOW, 'titles': [{'units': [MOVIE]}], **body})
    assert res.status_code == 409 and res.get_json()['code'] == 'stale'


def test_a_new_scan_or_an_old_list_is_stale(world):
    ask = {'generated_at': NOW, 'titles': [{'units': [MOVIE]}]}
    app._prune_job['job']['result']['generated_at'] = NOW - 4000
    assert _post('plan', {**ask, 'generated_at': NOW - 4000}).status_code == 409
    app._prune_job['job']['result']['generated_at'] = NOW
    db_set_meta('audit_generation', {'id': '2021-01-01T00:00:00'})
    assert _post('plan', ask).get_json()['code'] == 'stale'


def test_a_check_takes_fifty_titles_at_most(world):
    res = _post('plan', {'generated_at': NOW, 'titles': [{'units': [MOVIE]}] * 51})
    assert res.status_code == 400 and res.get_json()['code'] == 'too_many'
    assert _post('plan', {'generated_at': NOW, 'titles': []}).status_code == 400


# ── The delete ───────────────────────────────────────────────────────────────

def test_a_delete_takes_the_title_everywhere_in_order(world):
    op = _delete(_plan([MOVIE]))
    t = op['titles'][0]
    assert t['status'] == 'done' and t['message'] is None
    assert (t['now'], op['now'], op['later']) == (1005, 1005, 0)
    assert world.happened('monitor', 'delete', 'remove') == ['monitor', 'delete', 'remove']
    # The client was asked again after the library went, before the torrents did.
    names = [e[0] for e in world.events]
    assert 'list' in names[names.index('delete'):names.index('remove')]
    assert 'Film.mkv' not in world.on_disk() and 'Film.nfo' not in world.on_disk()
    assert not world.movies[9]['monitored'] and set(world.rows) == {PACK}
    assert 'Lone.mkv' in world.on_disk()
    world.nudge.assert_called_once()
    rec = _records()[0]
    assert rec['status'] == 'done' and rec['now'] == 1005 and rec['torrents'] == 2
    assert rec['names'] == ['Film.2001-GRP'] and rec['deleted_at']


def test_a_pack_s_seasons_go_together_and_the_next_season_is_left_alone(world):
    assert _delete(_plan([S1, S2]))['titles'][0]['status'] == 'done'
    assert (world.season(1), world.season(2), world.season(3)) == (False, False, True)
    assert not any(e['monitored'] for e in world.episodes.values() if e['seasonNumber'] < 3)
    assert world.episodes[420]['monitored']
    assert world.series[4]['monitored'] and world.series[4]['network'] == 'kept as it was'
    deletes = [e[3] for e in world.events if e[0] == 'delete']
    assert deletes == [{'episodeFileIds': [40, 41]}, {'episodeFileIds': [42, 43]}]


# ── Leaving Soon (P21 amendment 1): a deleted title leaves it ────────────────
# Plex's own answers are `test_prune_leaving.py`'s; here it's patched at the
# three calls, holding what each collection has.

def _leaving(*titles, items=None):
    held = items if items is not None else {'901': [k for t in titles for _s, k in t.get('plex') or ()]}
    db_set_meta(prune.LEAVING_KEY, {
        'titles': list(titles), 'size': 20, 'updated_at': '2020-01-01T00:00:00', 'problems': [],
        'collections': {'1': {'key': '901', 'kind': 'movie', 'items': len(held['901']), 'pinned': True}}})
    return held


def _in_leaving(units, *plex, found=True, **extra):
    return {'units': units, 'title': 'T', 'sub': '', 'since': '2020-01-01T00:00:00', 'found': found,
            'plex': [list(p) for p in plex], **extra}


def _plex_patched(held, fail=None):
    def remove(cfg, key, item):
        if fail:
            raise fail
        held[key].remove(item)
    return (patch.object(_plex, 'collection_remove', side_effect=remove),
            patch.object(_plex, 'collection_items', side_effect=lambda cfg, key: list(held[key])),
            patch.object(_plex, 'collection_delete'))


def test_a_deleted_title_is_taken_out_of_leaving_soon(world):
    held = _leaving(_in_leaving([MOVIE], ('1', '100')), _in_leaving([LONE], ('1', '110')))
    rm, items, dl = _plex_patched(held)
    with rm as rm, items, dl as dl:
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'done' and t['message'] == 'Taken out of Leaving Soon in Plex.'
    assert [c.args[1:] for c in rm.call_args_list] == [('901', '100')]
    assert held == {'901': ['110']} and not dl.called
    state = db_get_meta(prune.LEAVING_KEY)
    assert [x['units'] for x in state['titles']] == [[LONE]]
    assert state['collections']['1']['items'] == 1
    assert _records()[0]['message'] is None, 'the record keeps no Plex note: it would go stale'


def test_the_last_title_out_deletes_its_collection(world):
    held = _leaving(_in_leaving([MOVIE], ('1', '100')))
    rm, items, dl = _plex_patched(held)
    with rm, items, dl as dl:
        _delete(_plan([MOVIE]))
    assert [c.args[1:] for c in dl.call_args_list] == [('901',)]
    assert db_get_meta(prune.LEAVING_KEY)['collections'] == {}


def test_a_title_not_in_leaving_soon_asks_plex_nothing(world):
    held = _leaving(_in_leaving([LONE], ('1', '110')))
    rm, items, dl = _plex_patched(held)
    with rm as rm, items as items:
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'done' and t['message'] is None
    assert not rm.called and not items.called and held == {'901': ['110']}


def test_a_title_plex_never_found_is_only_dropped_from_the_list(world):
    held = _leaving(_in_leaving([MOVIE], found=False), _in_leaving([LONE], ('1', '110')))
    rm, items, dl = _plex_patched(held)
    with rm as rm, items:
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['message'] is None and not rm.called
    assert [x['units'] for x in db_get_meta(prune.LEAVING_KEY)['titles']] == [[LONE]]


def test_plex_not_answering_never_changes_the_delete(world):
    held = _leaving(_in_leaving([MOVIE], ('1', '100')))
    rm, items, dl = _plex_patched(held, fail=_plex.PlexError('Could not reach Plex (ConnectionError)'))
    with rm, items, dl:
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'done'
    assert t['message'] == ("It's still in Leaving Soon in Plex (Could not reach Plex (ConnectionError)); "
                            'the next update takes it out.')
    state = db_get_meta(prune.LEAVING_KEY)
    assert state['titles'] == [] and state['collections']['1']['key'] == '901', \
        "off the stored list, and the collection still known for the next update"
    with patch('app._prune_leaving_drop', side_effect=RuntimeError('boom')):
        t = _delete(_plan([LONE]), 'op2')['titles'][0]
    assert t['status'] == 'done' and 'may still be in Leaving Soon' in t['message']


def test_a_title_stored_before_its_items_were_kept_is_found_in_plex(world):
    held = _leaving({'units': [MOVIE], 'title': 'T', 'sub': '', 'since': '2020-01-01T00:00:00', 'found': True},
                    items={'901': ['100']})
    rm, items, dl = _plex_patched(held)
    with rm as rm, items, dl, patch.object(_plex, 'items', return_value={'100': {'type': 'movie', 'section': '1'}}) as ask:
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert ask.call_args.args[1] == ['100'], "the job's own key for the movie"
    assert [c.args[1:] for c in rm.call_args_list] == [('901', '100')]
    assert t['message'] == 'Taken out of Leaving Soon in Plex.'


def test_leaving_soon_waits_for_every_library_file_to_go(world):
    held = _leaving(_in_leaving([S1, S2], ('2', '201'), ('2', '202')), items={'901': []})
    world.fail['delete2'] = _http(500, 'disk error')
    rm, items, dl = _plex_patched(held)
    with rm as rm, items:
        t = _delete(_plan([S1, S2]))['titles'][0]
    assert t['status'] == 'partial' and 'Leaving Soon' not in t['message'] and not rm.called
    assert len(db_get_meta(prune.LEAVING_KEY)['titles']) == 1, 'half a pack is still in the library'


def test_a_delete_names_the_triage_rows_that_left(world):
    """The sidebar's Triage badge drops with them, not at the next scan."""
    rows = [{'path': f'{h}.mkv', 'hash': h, 'imported': True, 'status': 'Seeding',
             'tracker_health': 'unregistered'} for h in (MOVIE_A, PACK)]
    with patch.object(app, 'db_has_file_results', return_value=True), \
         patch.object(app, 'db_load_file_results', return_value=rows):
        assert _delete(_plan([MOVIE]))['triage_gone'] == [[MOVIE_A, True]]
        world.fail['remove'] = sources.SourceConnectionError('no')
        kept = _delete(_plan([S1, S2]), 'op2')
    assert kept['titles'][0]['status'] == 'partial' and kept['triage_gone'] == []


def test_a_title_whose_torrent_stayed_still_leaves_leaving_soon(world):
    held = _leaving(_in_leaving([MOVIE], ('1', '100')))
    world.fail['remove'] = sources.SourceConnectionError('no')
    rm, items, dl = _plex_patched(held)
    with rm, items, dl:
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'partial' and t['message'].endswith('Taken out of Leaving Soon in Plex.')
    assert 'Leaving Soon' not in _records()[0]['message']


def test_only_the_api_address_is_ever_asked(world):
    _delete(_plan([MOVIE], [S1, S2]))
    assert world.asked == {'http://radarr', 'http://sonarr'}


@pytest.mark.parametrize('flag, code, units', [
    ('ALLOW_LIBRARY_DELETE', 'library_delete_off', [LONE]),
    ('ALLOW_CLIENT_DELETE', 'client_delete_off', [MOVIE])])
def test_deleting_is_off_until_it_is_allowed(world, flag, code, units):
    world.cfg[flag] = False
    plan = _plan(units)
    assert plan['titles'][0]['status'] == 'ready', 'a check works with deleting off'
    res = _post('execute', {'plan_id': plan['id'], 'operation_id': 'op1'})
    assert res.status_code == 403 and res.get_json()['code'] == code
    assert not world.happened('monitor', 'delete', 'remove')
    world.cfg[flag] = True
    assert _delete(plan)['titles'][0]['status'] == 'done', 'the refusal did not use the check up'


def test_a_title_with_no_torrent_needs_only_the_library_permission(world):
    world.cfg['ALLOW_CLIENT_DELETE'] = False
    assert _delete(_plan([LONE]))['titles'][0]['status'] == 'done'
    assert 'Lone.mkv' not in world.on_disk()


def test_the_same_operation_again_deletes_nothing_twice(world):
    plan = _plan([MOVIE])
    first = _delete(plan)
    n = len(world.events)
    res = _post('execute', {'plan_id': plan['id'], 'operation_id': 'op1'}).get_json()
    assert res['replayed'] and res['op'] == first and len(world.events) == n
    res = _post('execute', {'plan_id': plan['id'], 'operation_id': 'op2'})
    assert res.status_code == 409 and res.get_json()['code'] == 'stale'
    assert _post('execute', {'plan_id': plan['id']}).status_code == 400


def test_a_check_left_open_too_long_deletes_nothing(world):
    plan = _plan([MOVIE])
    app._prune_ops[plan['id']]['finished_at'] -= app._PRUNE_PLAN_SECS + 1
    res = _post('execute', {'plan_id': plan['id'], 'operation_id': 'op1'})
    assert res.status_code == 409 and res.get_json()['code'] == 'stale'
    assert not world.happened('monitor', 'delete', 'remove')


@pytest.mark.parametrize('change', [
    lambda w: w.rows.pop(MOVIE_B),
    lambda w: w.rows[MOVIE_A].update(seeding_time=DAY),
    lambda w: w.use['playing'].add(('m', '100')),
    lambda w: _post('ignore', {'add': [{'units': [MOVIE]}]}),
])
def test_what_changed_since_the_check_refuses_the_title(world, change):
    plan = _plan([MOVIE], [LONE])
    change(world)
    op = _delete(plan)
    assert op['titles'][0]['status'] == 'refused'
    assert op['titles'][0]['message'].endswith('Nothing of it was deleted.')
    assert op['titles'][1]['status'] == 'done', 'and only that title'
    assert len(_records()) == 1 and 'Film.mkv' in world.on_disk()


def test_an_unmonitor_that_fails_deletes_nothing(world):
    world.fail['monitor1'] = _http(500, 'database is locked')
    op = _delete(_plan([MOVIE]))
    assert op['titles'][0]['status'] == 'failed'
    assert 'database is locked' in op['titles'][0]['message']
    assert not world.happened('delete', 'remove') and _records() == []
    world.nudge.assert_not_called()


def test_an_arr_that_still_monitors_it_is_not_deleted_from(world):
    """An unmonitor the arr accepted and didn't carry out would have it grabbed again."""
    world.on['monitor1'] = lambda: world.movies[9].update(monitored=True)
    assert _delete(_plan([MOVIE]))['titles'][0]['status'] == 'failed'
    assert not world.happened('delete')


def test_a_library_delete_refused_puts_monitoring_back(world):
    world.fail['delete'] = _http(409, 'Root folder is missing')
    op = _delete(_plan([S1, S2]))
    t = op['titles'][0]
    assert t['status'] == 'failed' and 'Root folder is missing' in t['message']
    assert (world.season(1), world.season(2)) == (True, True)
    # Exactly as it was: the one nobody wanted stays unwanted.
    assert [e['monitored'] for e in world.episodes.values()] == [True] * 4 + [False, True]
    assert not world.happened('remove') and _records() == [] and PACK in world.rows


def test_a_pack_that_stops_half_way_says_so_and_keeps_its_torrent(world):
    world.fail['delete2'] = _http(500, 'disk error')
    op = _delete(_plan([S1, S2]))
    t = op['titles'][0]
    assert t['status'] == 'partial' and 'disk error' in t['message']
    assert (world.season(1), world.season(2)) == (False, True), 'the season still there is monitored again'
    assert not world.happened('remove') and t['now'] == 0, 'the torrent still holds every byte'
    assert _records()[0]['status'] == 'partial' and _records()[0]['deleted_at']
    world.nudge.assert_called_once()


def test_a_delete_that_outlives_its_timeout_is_waited_for(world):
    """The arr goes on deleting after the request gives up."""
    world.fail['delete'] = TimeoutError()
    looks = []
    read = arr_prune.read_unit

    def slow(*a, **k):
        if 'delete' in world.happened('delete'):
            looks.append(1)
            if len(looks) in (2, 3):
                world.drop(38 + len(looks))
        return read(*a, **k)
    with patch('arr_prune.read_unit', side_effect=slow):
        world.ctx['groups'][1] = [[1], [], 0]
        world.ctx['units'][2][10] = 3
        world.ctx['groups'].append([[2], [], 0])
        world.rows.pop(PACK)
        for f in list(world.listings[PACK]):
            os.remove(f.replace('/remote', world.torrents))
        op = _delete(_plan([S1]))
    assert op['titles'][0]['status'] == 'done' and op['titles'][0]['now'] == 600


def test_a_torrent_that_joined_meanwhile_keeps_its_files(world):
    """Added while the arr was deleting: the last check before the torrents go."""
    new = 'd' * 40

    def join():
        world._torrent(new, 'Film.2001-GRP', 'movies', ['Film.2001-GRP/Film.mkv'], added_on=NOW)
    world.on['delete'] = join
    t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'partial' and 'started using its files' in t['message']
    assert not world.happened('remove') and 'Film.mkv' in world.on_disk()


@pytest.mark.parametrize('change', [
    lambda w: w.fail.update(list=sources.SourceConnectionError('down')),
    lambda w: w.report.update(instances_failed=[{'name': 'x'}]),
    lambda w: w.listings.update({MOVIE_A: None}),
])
def test_a_client_that_stops_answering_keeps_its_torrents(world, change):
    world.on['delete'] = lambda: change(world)
    t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'partial' and "weren't removed" in t['message']
    assert not world.happened('remove') and set(world.rows) >= {MOVIE_A, MOVIE_B}


def test_a_removal_the_client_refused_is_partial(world):
    world.fail['remove'] = sources.SourceConnectionError('no')
    t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'partial' and "2 of its 2 torrents couldn't be confirmed gone" in t['message']
    assert _records()[0]['status'] == 'partial'


# ── Rounds (P22): a title is counted once every library file of it is gone ───

def _old_record(status, rid):
    return {'id': rid, 'status': status, 'units': [S1], 'at': '2026-12-01T10:00:00',
            'deleted_at': '2026-12-01T10:05:00', 'title': 'Old', 'sub': 'S01'}


def test_a_deleted_title_is_counted_on_rounds_with_the_ones_before_it(world):
    db_set_meta('ns_progress', {'shoveled': 7})
    db_set_meta(prune.HISTORY_KEY, [_old_record('done', 'o1'), _old_record('done', 'o2'),
                                    _old_record('partial', 'o3')])
    assert _delete(_plan([S1, S2]))['titles'][0]['status'] == 'done'
    p = db_get_meta('ns_progress')
    assert (p['pruned'], p['prune_max'], p['shoveled']) == (3, 2, 7)
    assert _delete(_plan([MOVIE]), op_id='op2')['titles'][0]['status'] == 'done'
    assert db_get_meta('ns_progress')['pruned'] == 4, 'the records are counted once'


def test_a_title_whose_torrents_stayed_is_still_counted(world):
    db_set_meta('ns_progress', {})
    world.fail['remove'] = sources.SourceConnectionError('no')
    assert _delete(_plan([MOVIE]))['titles'][0]['status'] == 'partial'
    assert db_get_meta('ns_progress')['pruned'] == 1


def test_a_title_that_kept_library_files_is_not_counted(world):
    db_set_meta('ns_progress', {'shoveled': 7})
    world.fail['delete2'] = _http(500, 'disk error')
    assert _delete(_plan([S1, S2]))['titles'][0]['status'] == 'partial'
    assert db_get_meta('ns_progress') == {'shoveled': 7}


def test_a_title_that_deleted_nothing_is_not_counted(world):
    db_set_meta('ns_progress', {'shoveled': 7})
    world.fail['monitor1'] = _http(500, 'database is locked')
    assert _delete(_plan([MOVIE]))['titles'][0]['status'] == 'failed'
    assert db_get_meta('ns_progress') == {'shoveled': 7}


def test_rounds_failing_never_changes_the_delete(world, caplog):
    db_set_meta('ns_progress', {})
    with patch('rounds.record_prune', side_effect=RuntimeError('boom')), \
            caplog.at_level(logging.WARNING):
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'done' and world.happened('remove')
    assert "wasn't counted on Rounds" in caplog.text


def test_files_still_there_afterwards_are_not_counted_as_freed(world):
    world.on['delete'] = lambda: world.link(
        f'{world.torrents}/movies/Film.2001-GRP/Film.mkv', f'{world.torrents}/x.mkv')
    with patch('sources.remove_torrents', side_effect=lambda cfg, items, delete_files: [
            world.rows.pop(i['hash']) for i in items]):
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'done' and t['now'] == 0 and 'less than expected' in t['message']


def test_stop_finishes_the_title_in_hand_and_leaves_the_rest(world):
    world.on['delete'] = lambda: _post('op/op1/stop', {})
    op = _delete(_plan([MOVIE], [S1, S2], [LONE]))
    assert [t['status'] for t in op['titles']] == ['done', 'stopped', 'stopped']
    assert world.season(1) and 'Lone.mkv' in world.on_disk()


def test_a_client_lost_between_titles_stops_the_rest(world):
    world.on['remove'] = None
    del world.on['remove']
    plan = _plan([LONE], [MOVIE])
    world.on['delete'] = lambda: world.fail.update(list=sources.SourceConnectionError('down'))
    op = _delete(plan)
    assert [t['status'] for t in op['titles']] == ['done', 'refused']


def test_an_error_nobody_planned_for_is_recorded(world):
    with patch('app._prune_remove_torrents', side_effect=RuntimeError('boom')):
        t = _delete(_plan([MOVIE]))['titles'][0]
    assert t['status'] == 'partial' and 'RuntimeError' in t['message']
    assert _records()[0]['status'] == 'partial'
    with patch('arr_prune.delete_files', side_effect=RuntimeError('boom')):
        t = _delete(_plan([LONE]), 'op2')['titles'][0]
    # Unmonitored, nothing deleted: the record stays, or nothing could bring it back.
    assert t['status'] == 'failed' and _records()[0]['status'] == 'interrupted'
    assert not _records()[0]['deleted_at']


def test_two_deletes_never_run_at_once(world):
    plan, other = _plan([LONE]), _plan([MOVIE])
    with app._prune_ops_lock:
        app._prune_new_op('execute', 'busy', 1)
    for path, body in (('execute', {'plan_id': plan['id'], 'operation_id': 'op1'}),
                       ('plan', {'generated_at': NOW, 'titles': [{'units': [MOVIE]}]})):
        res = _post(path, body)
        assert res.status_code == 409 and res.get_json()['code'] == 'busy'
        assert res.get_json()['running'] == 'busy'
    assert other['state'] == 'done'


def test_the_log_names_no_title_file_torrent_or_person(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.fail['delete2'] = _http(500, f'could not delete {world.files[40]["path"]}')
    _delete(_plan([MOVIE], [S1, S2], [LONE]))
    _post('regrab', {'id': _records()[0]['id']})
    _ignored(world)
    text = caplog.text
    assert 'Prune' in text
    for private in ('Title ', 'Film', 'Show', 'Lone', world.base, MOVIE_A, PACK, 'a.example'):
        assert private not in text, private


# ── The record and the re-grab ───────────────────────────────────────────────

def _page():
    return app.app.test_client().get('/api/workflows/prune').get_json()


def test_the_page_drops_a_deleted_title_until_a_scan_that_began_later(world):
    _delete(_plan([MOVIE]))
    page = _page()
    assert page['gone'] == [MOVIE] and page['pruned'][0]['status'] == 'done'
    assert 'restore' not in page['pruned'][0] and 'op' not in page['pruned'][0]
    assert page['can_delete'] == {'library': True, 'torrents': True} and page['running'] is None
    # One that was already running can have seen it; one begun since can't.
    db_set_meta('audit_generation', {'id': '2999-01-01T00:00:00', 'started': '2020-01-01T00:00:00'})
    assert app._prune_page_state(world.cfg)['gone'] == [MOVIE]
    db_set_meta('audit_generation', {'id': '2999-01-01T00:00:00', 'started': '2999-01-01T00:00:00'})
    assert app._prune_page_state(world.cfg)['gone'] == []


def test_a_record_a_restart_cut_off_says_so(world):
    seen = []
    with patch('app._prune_remove_torrents',
               side_effect=lambda *a, **_k: seen.append(app._prune_page_state(world.cfg)) or None):
        _delete(_plan([MOVIE]))
    assert seen[0]['pruned'][0]['status'] == 'running' and seen[0]['running'] == 'op1'
    db_set_meta(prune.HISTORY_KEY, [{**_records()[0], 'status': 'running', 'op': 'before the restart'}])
    assert app._prune_page_state(world.cfg)['pruned'][0]['status'] == 'interrupted'


def test_a_regrab_monitors_what_had_a_file_and_searches(world):
    world.episodes[401]['monitored'] = False      # had a file, nobody monitored it
    _delete(_plan([S1, S2]))
    rec = _records()[0]
    world.cfg.update(ALLOW_LIBRARY_DELETE=False)  # it downloads; it needs no permission to delete
    res = _post('regrab', {'id': rec['id']}).get_json()
    assert res['status'] == 'success' and res['searching'] == ['Sonarr'] and res['problems'] == []
    assert [world.episodes[i]['monitored'] for i in (400, 401, 402, 403)] == [True] * 4
    assert not world.episodes[410]['monitored'], 'the one nobody wanted'
    assert [e[3] for e in world.events if e[0] == 'search'] == [
        {'name': 'SeasonSearch', 'seriesId': 4, 'seasonNumber': 1},
        {'name': 'SeasonSearch', 'seriesId': 4, 'seasonNumber': 2}]
    assert res['pruned'][0]['regrabbed_at']


def test_a_regrab_sonarr_would_skip_is_not_called_a_search(world):
    _delete(_plan([S1, S2]))
    world.series[4]['monitored'] = False
    res = _post('regrab', {'id': _records()[0]['id']})
    assert res.status_code == 502 and "doesn't monitor the series" in res.get_json()['message']
    assert not world.happened('search') and not _records()[0]['regrabbed_at']


def test_a_regrab_of_a_title_the_arr_dropped_says_so(world):
    _delete(_plan([MOVIE]))
    world.movies.pop(9)
    res = _post('regrab', {'id': _records()[0]['id']})
    assert res.status_code == 502 and 'no longer has it' in res.get_json()['message']
    assert _post('regrab', {'id': 'nope'}).status_code == 404


# ── The arr half on its own ──────────────────────────────────────────────────

def _conn(service):
    return {'id': service, 'service': service, 'name': service.title(), 'base_url': f'http://{service}',
            'api_key': 'k', 'external_url': 'https://outside.example'}


def test_a_season_is_unmonitored_by_its_own_flag(world):
    """Unmonitoring the episodes alone leaves the flag on, and an episode added
    later takes it."""
    arr_prune.unmonitor(_conn('sonarr'), 4, 1)
    (event, method, path, body), = [e for e in world.events if e[0] != 'list']
    assert (method, path) == ('PUT', '/api/v3/series/4')
    assert [s['monitored'] for s in body['seasons']] == [False, True, True]
    assert body['network'] == 'kept as it was', "the series goes back whole"


def test_an_episode_left_monitored_is_unmonitored_by_name(world):
    """The season's flag was off already, so setting it changes nothing."""
    world.series[4]['seasons'][0]['monitored'] = False
    arr_prune.unmonitor(_conn('sonarr'), 4, 1)
    assert [(e[0], e[3]) for e in world.events] == [
        ('episodes', {'episodeIds': [400, 401], 'monitored': False})]


@pytest.mark.parametrize('error, code, says', [
    (_http(404), 'gone', 'no longer has it'),
    (_http(409, 'Root folder is missing'), 'refused', 'Root folder is missing'),
    (_http(500), 'refused', 'HTTP 500'),
    (TimeoutError(), 'unreachable', "didn't answer")])
def test_an_arr_error_is_told_apart(world, error, code, says):
    world.fail['GET'] = error
    with pytest.raises(arr_prune.ArrError) as e:
        arr_prune.read_unit(world.cfg, _conn('radarr'), 9, None)
    assert e.value.code == code and says in str(e.value)


def test_a_unit_s_files_are_read_where_auditorr_sees_them(world):
    conn = {**_conn('radarr'), 'media_path': world.media, 'local_media_path': '/data/media'}
    got = arr_prune.read_unit(world.cfg, conn, 9, None)
    assert got['files'][0]['path'] == '/data/media/movies/Film (2001)/Film.mkv'


@pytest.mark.parametrize('answer, want', [
    ({'recycleBin': '/bin', 'recycleBinCleanupDays': 0}, {'on': True, 'days': 0}),
    ({'recycleBin': '', 'recycleBinCleanupDays': 7}, {'on': False, 'days': 7}),
    ({}, None), ([], None)])
def test_the_recycling_bin_is_read_or_unknown(answer, want):
    with patch('arr._arr_get', return_value=answer):
        assert arr_prune.recycle_bin(_conn('radarr')) == want


# ── Ignoring (P18) ───────────────────────────────────────────────────────────

def test_ignoring_and_putting_back(world):
    res = _post('ignore', {'add': [{'units': [MOVIE], 'title': 'Film', 'sub': '2001'}]}).get_json()
    assert res['added'] == 1 and res['ignored'][0]['units'] == [MOVIE]
    assert _page()['ignored'] == res['ignored']
    again = _post('ignore', {'add': [{'units': [MOVIE], 'title': 'Film'}]}).get_json()
    assert again['added'] == 0 and len(again['ignored']) == 1
    back = _post('ignore', {'remove': [res['ignored'][0]['id']]}).get_json()
    assert back['removed'] == 1 and back['ignored'] == []
    assert _plan([MOVIE])['titles'][0]['status'] == 'ready'
    assert world.nudge.call_count == 0


@pytest.mark.parametrize('body', [
    {}, {'add': [{'units': []}]}, {'add': [{'units': [['x', 'lidarr', 1, None]]}]},
    {'add': [{'units': [['x', 'radarr', 1, 2]]}]}, {'add': [{'units': [['x', 'sonarr', '1', 2]]}]}])
def test_a_title_that_cannot_be_read_is_not_ignored(world, body):
    assert _post('ignore', body).status_code == 400
    assert db_get_meta(prune.IGNORED_KEY) == []


def test_a_whole_show_takes_over_its_seasons_and_the_ones_to_come():
    ids = iter('abcdef')
    entries, _ = prune.add_ignored([], [{'units': [S1]}, {'units': [MOVIE]}], 't', lambda: next(ids))
    show = ['sonarr-default', 'sonarr', 4, None]
    entries, added = prune.add_ignored(entries, [{'units': [show], 'title': 'Show'}], 't', lambda: next(ids))
    assert added == 1 and [e['units'] for e in entries] == [[MOVIE], [show]]
    assert prune.ignored_by(entries, [['sonarr-default', 'sonarr', 4, 9]])
    assert not prune.ignored_by(entries, [['sonarr-default', 'sonarr', 5, 1]])
    assert not prune.ignored_by(entries, [['sonarr', 'other', 4, 1]]), 'ids are per instance'
    # A season of it adds nothing, and a movie's None is the movie.
    assert prune.add_ignored(entries, [{'units': [S2]}], 't', lambda: 'x')[1] == 0


def test_one_ignored_season_takes_the_pack_it_is_in():
    entries, _ = prune.add_ignored([], [{'units': [S1]}], 't', lambda: 'a')
    assert prune.ignored_by(entries, [S1, S2])['id'] == 'a'
    assert prune.ignored_by(entries, [S2]) is None


# ── What else it touches ─────────────────────────────────────────────────────

def test_a_torrent_of_loose_files_is_not_its_whole_category():
    """The client gives a torrent added without its own folder the save path as
    its content path, which holds everything in the category."""
    rows = [{'reg': 'x', 'name': 'Loose', 'save_path': '/d/tv', 'content_path': '/d/tv', 'added_on': 1},
            {'reg': 'y', 'name': 'Film', 'save_path': '/d/movies', 'content_path': '/d/movies/Film.mkv',
             'added_on': 1}]
    index = prune.RootIndex(rows)
    assert {r['reg'] for r in index.near('/d/movies/Film.mkv')} == {'y'}
    assert index.near('/d/tv/Show/a.mkv') == [] and index.near('/d/mov') == []
    assert {r['reg'] for r in index.near('/d/movies')} == {'y'}


def test_trumped_and_triage_keep_their_own_search():
    """Prune hands the ownership check its own; nobody else's changed."""
    rows = [{'hash': 'a', 'instance_id': None, 'name': 'x', 'save_path': '/d', 'size': 100}]
    with patch('app._trump_candidates', return_value=(rows, {'bounded': False})) as near, \
            patch('app.sources.fetch_torrent_file_paths', return_value={'a': ['/d/x']}):
        own = app._removal_ownership({}, rows, ['a'])
    assert near.called and app._removal_file_decision(own, 'a', {'a'}) == ('delete', 'requested')


def test_the_setting_is_off_by_default_kept_by_an_older_page_and_reported():
    import debug
    from db import DEFAULT_CONFIG
    assert DEFAULT_CONFIG['ALLOW_LIBRARY_DELETE'] is False
    assert app._prune_config({}, {'ALLOW_LIBRARY_DELETE': True})['ALLOW_LIBRARY_DELETE'] is True
    assert app._prune_config({'ALLOW_LIBRARY_DELETE': False},
                             {'ALLOW_LIBRARY_DELETE': True})['ALLOW_LIBRARY_DELETE'] is False
    assert debug._sanitized_config({'ALLOW_LIBRARY_DELETE': True})['allow_library_delete'] is True


def test_the_debug_report_carries_no_ignored_or_deleted_title(world):
    _post('ignore', {'add': [{'units': [LONE], 'title': 'A Private Film', 'sub': ''}]})
    _delete(_plan([MOVIE]))
    text = app.app.test_client().get('/api/debug/report').get_data(as_text=True)
    assert 'A Private Film' not in text and 'Film.2001-GRP' not in text and 'Title 9' not in text
