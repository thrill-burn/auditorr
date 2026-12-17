"""Prune's page half (PRUNE P1, P6, P8): Plex and Tautulli read, joined to units.

The page's job joins the scan's `prune` row to what it asks when the page
opens. Each join here is by path or by Plex's own keys, never by title (B15),
and a unit Plex doesn't place is unknown, never "never watched" (P1).
"""

import time
from datetime import date
from unittest.mock import patch

import pytest

import app
import arr
import prune
import sources
import watch
from watch import _plex, _tautulli


ROOT = '/data/media'
MOVIE = ['radarr', 'radarr', 9, None]
S1 = ['sonarr', 'sonarr', 4, 1]
S2 = ['sonarr', 'sonarr', 4, 2]
LONE = ['radarr', 'radarr', 11, None]


def _row():
    """Four units; the movie and the show's seasons in groups with torrents."""
    def _unit(u):
        return tuple(u[:2]), u[2], u[3]

    units = prune.UnitIndex()
    units.add(f'{ROOT}/movies/Film (2001)/Film.mkv', *_unit(MOVIE), '2020-01-01T00:00:00Z')
    units.add(f'{ROOT}/tv/Show/Season 1/S01E01.mkv', *_unit(S1), '2021-01-01T00:00:00Z')
    units.add(f'{ROOT}/tv/Show/Season 2/S02E01.mkv', *_unit(S2), '2021-02-01T00:00:00Z')
    units.add(f'{ROOT}/movies/Lone (2010)/Lone.mkv', *_unit(LONE), '')
    units.freeze()
    jh = prune.pack_int64(units.by_stable.h)
    import base64
    ju = base64.b64encode(units.by_stable.v.tobytes()).decode()
    return {'version': 1, 'enabled': True,
            'units': [MOVIE + [1000, 1, 0, 1000, 0, 1577836800, 0],
                      S1 + [300, 1, 0, 300, 0, 1609459200, 1],
                      S2 + [400, 1, 0, 400, 0, 1612137600, 1],
                      LONE + [250, 1, 0, 0, 0, None, 2]],
            'groups': [[[0], [['A', 'a.example'], ['B', 'b.example']], 7],
                       [[1, 2], [['P', 'a.example']], 0],
                       [[3], [], 0]],
            'join': {'h': jh, 'u': ju}}


TITLES = [
    {'service': 'radarr', 'connection_id': 'radarr', 'arr_id': 9, 'title': 'Film', 'year': 2001,
     'folder': f'{ROOT}/movies/Film (2001)', 'status': 'released', 'monitored': True, 'tags': (3,)},
    {'service': 'sonarr', 'connection_id': 'sonarr', 'arr_id': 4, 'title': 'Show', 'year': 2019,
     'folder': f'{ROOT}/tv/Show', 'status': 'ended', 'monitored': True, 'tags': ()},
    {'service': 'radarr', 'connection_id': 'radarr', 'arr_id': 11, 'title': 'Lone', 'year': 2010,
     'folder': f'{ROOT}/movies/Lone (2010)', 'status': 'released', 'monitored': False, 'tags': ()},
]
CFG = {'PLEX_URL': 'http://plex:32400', 'PLEX_TOKEN': 't', 'MEDIA_PATH': ROOT,
       'PLEX_PATH': '/plex', 'PLEX_LOCAL_PATH': ROOT,
       'PRUNE_KEEP_LABEL': 'keep', 'PRUNE_KEEP_TAG': 'keep'}
LIB = {'movies': [{'key': '100', 'files': ['/plex/movies/Film (2001)/Film.mkv'], 'labels': []},
                  {'key': '101', 'files': ['/plex/movies/Other (1999)/Other.mkv'], 'labels': []}],
       'shows': [{'key': '200', 'folders': ['/plex/tv/Show'], 'labels': ['Keep']},
                 {'key': '201', 'folders': ['/plex/tv/Elsewhere'], 'labels': []}]}
DAY = 86400


def _play(kind, key, at, pct=100, show='', season=None, episode=None, user='1', src=None,
          until=None):
    p = {'kind': kind, 'key': key, 'show': show, 'season': season, 'episode': episode,
         'at': at, 'pct': pct, 'user': user}
    if src:
        p['src'] = src
    if src == 'tautulli':
        p['until'] = until
    return p


def _join(lib=LIB, plays=(), titles=TITLES, tags=None):
    return prune.join_watch(CFG, _row(), titles, tags or {}, lib, list(plays),
                            lambda p: watch.local_path(CFG, p))


def test_a_movie_is_placed_by_its_file_and_a_show_by_its_folder():
    per, _ = _join()
    assert [u['in_plex'] for u in per] == [True, True, True, False]


def test_a_unit_plex_does_not_list_is_unknown_never_unwatched():
    per, _ = _join(lib={'movies': [], 'shows': []})
    assert not any(u['in_plex'] for u in per)


def test_plays_join_by_rating_key_and_by_show_and_season():
    plays = [_play('movie', '100', 10 * DAY, 92),
             _play('episode', '900', 20 * DAY, 40, show='200', season=2, episode=1),
             _play('episode', '901', 21 * DAY, 100, show='200', season=1, episode=1),
             _play('movie', '101', 5 * DAY),                       # Plex has it, no unit
             _play('episode', '902', 5 * DAY, show='200', season=7),   # season not on disk
             _play('episode', '903', 5 * DAY, show='201', season=1),   # show no arr holds
             _play('movie', '555', 5 * DAY),                       # Plex no longer lists it
             _play('episode', '904', 5 * DAY, show='777', season=1)]
    per, counts = _join(plays=plays)
    assert per[0]['plays'] == [[10, 92, None]]
    assert per[1]['plays'] == [[21, 100, 1]] and per[2]['plays'] == [[20, 40, 1]]
    assert counts == {'plays': 8, 'joined': 3, 'joined_plex': 0, 'elsewhere': 3, 'unjoined': 2,
                      'movies_placed': 1, 'shows_placed': 1, 'shows_no_folder': 0}


def test_a_show_plex_gives_no_folder_is_counted_and_its_seasons_stay_unknown():
    lib = {'movies': [], 'shows': [{'key': '200', 'folders': [], 'labels': []}]}
    per, counts = _join(lib=lib, plays=[_play('episode', '9', DAY, show='200', season=1)])
    assert not per[1]['in_plex'] and not per[2]['in_plex']
    assert counts['shows_no_folder'] == 1 and counts['shows_placed'] == 0
    assert counts['elsewhere'] == 1 and counts['joined'] == 0


def test_keep_is_a_plex_label_or_an_arr_tag_in_any_case():
    per, _ = _join(tags={'radarr': {3: 'Keep'}})
    assert per[0]['kept'] == 'tag'
    assert per[1]['kept'] == per[2]['kept'] == 'label'
    assert per[3]['kept'] is None
    per, _ = _join(tags={'radarr': None})        # the arr didn't answer for its tags
    assert per[0]['kept'] is None


def test_a_show_matched_by_title_alone_is_not_placed():
    lib = {'movies': [], 'shows': [{'key': '200', 'folders': ['/plex/tv/Show (2019)'],
                                    'labels': []}]}
    per, _ = _join(lib=lib)
    assert not per[1]['in_plex'] and not per[2]['in_plex']


def test_a_plex_path_maps_to_the_media_path_when_no_local_path_is_set():
    cfg = {'PLEX_PATH': '/plex', 'MEDIA_PATH': '/data/media'}
    assert watch.local_path(cfg, '/plex/movies/A.mkv') == '/data/media/movies/A.mkv'
    assert watch.local_path({'MEDIA_PATH': '/x'}, '/plex/movies/A.mkv') == '/plex/movies/A.mkv'


# ── Torrents ────────────────────────────────────────────────────────────────

A_ADDED, A_LAST = prune.day_epoch(date(2025, 6, 1)), prune.day_epoch(date(2026, 1, 19)) + 3600


def _live(**over):
    base = {'A': {'hash': 'A', 'instance_id': None, 'uploaded': 900, 'state': 'uploading',
                  'seeding_time': 86400 * 40, 'added_on': A_ADDED, 'last_activity': A_LAST,
                  'num_complete': 3},
            'P': {'hash': 'P', 'instance_id': None, 'uploaded': 10, 'state': 'stalledUP',
                  'seeding_time': 5, 'added_on': prune.day_epoch(date(2026, 1, 5)),
                  'last_activity': 0, 'num_complete': 1}}
    base.update(over)
    return [r for r in base.values() if r is not None]


def test_a_registration_the_client_no_longer_lists_is_gone():
    point = prune.plan_upload_point(date(2026, 1, 1), {prune.stable_hash('A'): 400}, [])
    groups, first = prune.torrent_facts(_row(), _live(), list(point['write'].items()),
                                        date(2026, 1, 20), windows=(7, 30))
    a, b = groups[0]['regs']
    assert a['tracker'] == 'a.example' and a['seeders'] == 3
    # 7 days is inside the history; 30 starts before it, so the 400 before the
    # first point is spread over the torrent's life up to it (P14).
    ws = prune.day_epoch(date(2025, 12, 21))
    c = int(400 * (ws - A_ADDED) / (prune.day_epoch(date(2026, 1, 1)) - A_ADDED))
    assert a['up'] == [500, 900 - c] and a['est'] == [False, True]
    assert b == {'tracker': 'b.example', 'gone': True}
    assert groups[0]['extra'] == 7 and groups[1]['units'] == [1, 2]
    p = groups[1]['regs'][0]
    assert p['up'] == [10, 10] and p['est'] == [False, False], 'added since the first point: all of it'
    assert first == '2026-01-01'


def _facts_with(baseline):
    point = prune.plan_upload_point(date(2026, 1, 1), {prune.stable_hash('A'): 400}, [])
    groups, _first = prune.torrent_facts(_row(), _live(), list(point['write'].items()),
                                         date(2026, 1, 20), windows=(30,), baseline=baseline)
    return groups[0]['regs'][0]


def test_the_baseline_says_when_the_upload_before_the_first_point_stopped():
    """A idled from Dec 1 (as the scan that took the baseline read it) until it
    woke on Jan 19: none of the 400 falls in a window from Dec 21."""
    early = prune.encode_point({prune.stable_hash('A'): prune.day_epoch(date(2025, 12, 1))})
    a = _facts_with(('2026-01-01', early))
    assert a['up'] == [500] and a['est'] == [False]
    # Taken before the first point, it can't say when the upload before it stopped.
    a = _facts_with(('2025-12-31', early))
    assert a['up'][0] > 500 and a['est'] == [True]
    # A later live reading never overrides an earlier one, nor the other way about.
    late = prune.encode_point({prune.stable_hash('A'): A_LAST + 86400})
    assert _facts_with(('2026-01-01', late)) == _facts_with(None)


def test_a_client_that_could_not_be_asked_makes_every_registration_unknown():
    groups, first = prune.torrent_facts(_row(), None, [], date(2026, 1, 20))
    assert all(r == {'tracker': r['tracker'], 'unknown': True}
               for g in groups for r in g['regs'])
    assert first is None


def test_the_unit_rows_carry_the_arr_s_title_and_none_where_it_has_none():
    per, _ = _join()
    rows = prune.unit_rows(_row(), TITLES[:1], per)
    assert rows[0]['title'] == 'Film' and rows[0]['monitored'] is True and rows[0]['in_plex']
    assert rows[1]['title'] is None and rows[1]['monitored'] is None
    assert prune.unit_rows(_row(), TITLES, None)[0]['in_plex'] is None


# ── The backends ────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _Session:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        return self.answer(url, params or {}, headers or {})


def test_plex_pages_a_listing_until_it_is_whole():
    items = [{'ratingKey': str(i), 'Media': [{'Part': [{'file': f'/plex/m/{i}.mkv'}]}],
              'Label': [{'tag': 'keep'}] if i == 3 else []} for i in range(7)]

    def answer(url, params, headers):
        start, size = int(headers['X-Plex-Container-Start']), int(headers['X-Plex-Container-Size'])
        return _Resp({'MediaContainer': {'totalSize': 7, 'Metadata': items[start:start + size]}})
    s = _Session(answer)
    with patch.object(_plex, 'PAGE', 3):
        movies = _plex.movies(CFG, '1', session=s)
    assert [m['key'] for m in movies] == [str(i) for i in range(7)]
    assert movies[3]['labels'] == ['keep'] and movies[0]['files'] == ['/plex/m/0.mkv']
    assert len(s.calls) == 3 and s.calls[0][1] == {'type': 1}
    assert s.calls[0][2]['X-Plex-Token'] == 't'


def _plex_server(shows_listed, folders, calls):
    """A Plex that answers as a real one does (P12): its section listing gives a
    show no `Location`, and `/library/metadata/{k1,k2,…}` gives each its own.
    `shows_listed` is the listing's rows, `folders` `{key: [path]}`."""
    def answer(url, params, headers):
        path = url[len('http://plex:32400'):]
        calls.append(path)
        if path == '/library/sections':
            return _Resp({'MediaContainer': {'Directory': [
                {'key': '1', 'type': 'movie', 'title': 'Movies', 'Location': [{'path': '/plex/movies'}]},
                {'key': '2', 'type': 'show', 'title': 'TV', 'Location': [{'path': '/plex/tv'}]}]}})
        if path == '/library/sections/1/all':
            return _Resp({'MediaContainer': {'totalSize': 1, 'Metadata': [
                {'ratingKey': '100', 'Media': [{'Part': [{'file': '/plex/movies/Film (2001)/Film.mkv'}]}]}]}})
        if path == '/library/sections/2/all':
            return _Resp({'MediaContainer': {'totalSize': len(shows_listed), 'Metadata': shows_listed}})
        if path.startswith('/library/metadata/'):
            keys = path[len('/library/metadata/'):].split(',')
            return _Resp({'MediaContainer': {'Metadata': [
                {'ratingKey': k, 'type': 'show', 'Location': [{'path': p} for p in folders[k]]}
                for k in keys if k in folders]}})
        return _Resp({}, status=404)
    return _Session(answer)


def test_a_show_s_folder_comes_from_its_metadata_since_the_listing_has_none():
    calls = []
    listed = [{'ratingKey': '200', 'type': 'show', 'Label': [{'tag': 'Keep'}]},
              {'ratingKey': '201', 'type': 'show'},
              {'ratingKey': '202', 'type': 'show', 'Location': [{'path': '/plex/tv/Listed'}]}]
    s = _plex_server(listed, {'200': ['/plex/tv/Show'], '201': ['/plex/tv/Elsewhere'],
                              '202': ['/plex/tv/Listed']}, calls)
    with patch.object(_plex.requests, 'get', s.get), patch.object(_plex, 'METADATA_BATCH', 1):
        lib = watch.library(CFG)
    assert {x['key']: x['folders'] for x in lib['shows']} == {
        '200': ['/plex/tv/Show'], '201': ['/plex/tv/Elsewhere'], '202': ['/plex/tv/Listed']}
    # One call per batch, and only for the shows the listing gave no folder.
    assert [c for c in calls if c.startswith('/library/metadata/')] == \
        ['/library/metadata/200', '/library/metadata/201']
    # Joined as the page joins it: the series' seasons are found by its folder.
    per, counts = _join(lib=lib, plays=[_play('episode', '9', DAY, show='200', season=1, episode=1)])
    assert per[1]['in_plex'] and per[2]['in_plex'] and per[1]['kept'] == 'label'
    assert per[1]['plays'] == [[1, 100, 1]]
    assert counts['shows_placed'] == 1 and counts['shows_no_folder'] == 0
    assert counts['movies_placed'] == 1


def test_a_show_whose_metadata_has_no_folder_is_left_with_none():
    calls = []
    s = _plex_server([{'ratingKey': '200', 'type': 'show'}, {'ratingKey': '201', 'type': 'show'}],
                     {'200': [], '201': ['/plex/tv/Elsewhere']}, calls)
    with patch.object(_plex.requests, 'get', s.get):
        lib = watch.library(CFG)
    assert {x['key']: x['folders'] for x in lib['shows']} == {'200': [], '201': ['/plex/tv/Elsewhere']}
    assert calls.count('/library/metadata/200,201') == 1, 'one call for both'
    _per, counts = _join(lib=lib)
    assert counts['shows_no_folder'] == 1


@pytest.mark.parametrize('resp, needle', [
    (_Resp({}, status=401), 'token'),
    (_Resp({}, status=500), 'HTTP 500'),
    (_Resp(ValueError('html')), 'not JSON'),
    (_Resp({'nope': 1}), 'MediaContainer'),
])
def test_plex_says_what_went_wrong_and_never_the_token(resp, needle):
    with pytest.raises(_plex.PlexError) as e:
        _plex.sections(CFG, session=_Session(lambda *a: resp))
    assert needle in str(e.value) and 't' not in str(e.value).split()


def test_plex_history_is_completed_views_with_the_show_and_season():
    rows = [{'type': 'episode', 'ratingKey': '9', 'grandparentKey': '/library/metadata/200',
             'parentIndex': 2, 'index': 5, 'viewedAt': 1700000000, 'accountID': 1},
            {'type': 'movie', 'key': '/library/metadata/100', 'viewedAt': 1690000000,
             'accountID': 4},
            {'type': 'track', 'ratingKey': '1', 'viewedAt': 1}]
    s = _Session(lambda *a: _Resp({'MediaContainer': {'totalSize': 3, 'Metadata': rows}}))
    plays = _plex.history(CFG, session=s)
    assert plays == [
        {'kind': 'episode', 'key': '9', 'show': '200', 'season': 2, 'episode': 5,
         'at': 1700000000, 'pct': 100, 'user': '1', 'src': 'plex'},
        {'kind': 'movie', 'key': '100', 'show': '', 'season': None, 'episode': None,
         'at': 1690000000, 'pct': 100, 'user': '4', 'src': 'plex'}]


def _plex_now(sessions, history, calls):
    """Plex's two live answers a delete asks for (P20): what's playing, and the
    views since a moment, filtered by its own `viewedAt>` spelling."""
    def answer(url, params, headers):
        calls.append((url[len('http://plex:32400'):], params))
        if url.endswith('/status/sessions'):
            return _Resp({'MediaContainer': {'size': len(sessions), 'Metadata': sessions}} if sessions
                         else {'MediaContainer': {'size': 0}})
        rows = [h for h in history if h['viewedAt'] >= params.get('viewedAt>', 0)]
        return _Resp({'MediaContainer': {'totalSize': len(rows), 'Metadata': rows}})
    return _Session(answer)


def test_what_is_in_use_is_everyone_s_sessions_and_the_views_since_the_list():
    calls = []
    s = _plex_now(
        [{'type': 'movie', 'ratingKey': '100', 'User': {'id': '9'}},
         {'type': 'episode', 'ratingKey': '9', 'grandparentRatingKey': '200', 'parentIndex': 2},
         {'type': 'episode', 'ratingKey': '8', 'grandparentKey': '/library/metadata/201'},
         {'type': 'track', 'ratingKey': '7'}],
        [{'type': 'episode', 'ratingKey': '5', 'grandparentKey': '/library/metadata/300',
          'parentIndex': 1, 'index': 1, 'viewedAt': 2000, 'accountID': 4},
         {'type': 'movie', 'key': '/library/metadata/101', 'viewedAt': 999, 'accountID': 1}], calls)
    with patch.object(_plex.requests, 'get', s.get):
        use = watch.in_use(TCFG, 1000.7)
    assert use['playing'] == {('m', '100'), ('s', '200', 2), ('s', '201', None)}
    assert use['watched'] == {('s', '300', 1)}
    # Plex alone, though Tautulli is set: every play is one of its sessions.
    assert [c[0] for c in calls] == ['/status/sessions', '/status/sessions/history/all']
    assert calls[1][1]['viewedAt>'] == 1000


def test_a_plex_that_ignores_the_filter_still_answers_only_the_views_since():
    rows = [{'type': 'movie', 'ratingKey': '1', 'viewedAt': 2000}, {'type': 'movie', 'ratingKey': '2', 'viewedAt': 10}]
    s = _Session(lambda *a: _Resp({'MediaContainer': {'totalSize': 2, 'Metadata': rows}}))
    assert [p['key'] for p in _plex.history(CFG, session=s, since=1000)] == ['1']


def test_nothing_is_in_use_only_when_plex_says_so():
    with patch.object(_plex.requests, 'get', _plex_now([], [], []).get):
        assert watch.in_use(CFG, 0) == {'playing': set(), 'watched': set()}
    down = _Session(lambda *a: _Resp({}, status=500))
    with patch.object(_plex.requests, 'get', down.get), pytest.raises(watch.WatchError):
        watch.in_use(CFG, 0)


TCFG = dict(CFG, TAUTULLI_URL='http://tautulli:8181', TAUTULLI_API_KEY='k')


def test_tautulli_pages_history_and_reads_how_far_each_play_got():
    rows = [{'media_type': 'episode', 'rating_key': 9, 'grandparent_rating_key': 200,
             'parent_media_index': '2', 'media_index': '5', 'date': 1700000000,
             'stopped': 1700002400, 'percent_complete': 64, 'user_id': 123},
            {'media_type': 'movie', 'rating_key': 100, 'date': 1690000000,
             'percent_complete': 130, 'user_id': 456},
            {'media_type': 'track', 'rating_key': 1, 'date': 1}]

    def answer(url, params, headers):
        start = params['start']
        page = rows[start:start + 2]
        return _Resp({'response': {'result': 'success',
                                   'data': {'recordsFiltered': 3, 'data': page}}})
    s = _Session(answer)
    with patch.object(_tautulli, 'PAGE', 2):
        plays = _tautulli.history(TCFG, session=s)
    assert [p['pct'] for p in plays] == [64, 100]
    assert plays[0] == {'kind': 'episode', 'key': '9', 'show': '200', 'season': 2, 'episode': 5,
                        'at': 1700000000, 'pct': 64, 'user': '123', 'src': 'tautulli',
                        'until': 1700002400}
    assert plays[1]['until'] is None, 'no stop time read as none, never as 0'
    assert len(s.calls) == 2 and s.calls[0][1]['grouping'] == 1
    assert s.calls[0][0] == 'http://tautulli:8181/api/v2'


def test_tautulli_refusing_says_so():
    s = _Session(lambda *a: _Resp({'response': {'result': 'error', 'message': 'Invalid apikey'}}))
    with pytest.raises(_tautulli.TautulliError) as e:
        _tautulli.user_names(TCFG, session=s)
    assert 'Invalid apikey' in str(e.value)


def test_viewers_count_only_picks_of_the_source_in_use():
    assert watch.viewer_filter(dict(TCFG, PRUNE_WATCH_USERS=None)) == (None, 0)
    assert watch.viewer_filter(dict(TCFG, PRUNE_WATCH_USERS=['t:1', 'p:1'])) == ({'1'}, 1)
    # Every pick from the other source: everyone counts, and the page is told.
    assert watch.viewer_filter(dict(CFG, PRUNE_WATCH_USERS=['t:1', 't:2'])) == (None, 2)
    # Picked, but nobody ticked yet: everyone, never no one (which would read
    # every title as never watched and the whole library as candidates).
    assert watch.viewer_filter(dict(CFG, PRUNE_WATCH_USERS=[])) == (None, 0)


def _plays(cfg, taut=(), plex=()):
    with patch.object(watch._tautulli, 'history', return_value=[dict(p) for p in taut]), \
            patch.object(watch._plex, 'history', return_value=[dict(p) for p in plex]):
        return watch.plays(cfg)


def test_an_empty_pick_counts_every_play():
    hist = [_play('movie', '1', 1, user='1'), _play('movie', '2', 1, user='2')]
    got = _plays(dict(TCFG, PRUNE_WATCH_USERS=[]), taut=hist)
    assert len(got['plays']) == 2 and got['viewers'] == 'all'


def test_plays_by_other_viewers_are_left_out():
    hist = [_play('movie', '1', 1, user='1'), _play('movie', '2', 1, user='2')]
    got = _plays(dict(TCFG, PRUNE_WATCH_USERS=['t:2']), taut=hist)
    assert [p['key'] for p in got['plays']] == ['2'] and got['viewers'] == 1
    assert got['sources'] == ['tautulli', 'plex']


# ── Both histories, merged (P15) ────────────────────────────────────────────

T0 = 30 * DAY + 20 * 3600       # an evening


def _t(kind, key, at, pct=100, until=None, **kw):
    return _play(kind, key, at, pct, src='tautulli', until=at + 2400 if until is None else until, **kw)


def _p(kind, key, at, **kw):
    return _play(kind, key, at, 100, src='plex', **kw)


def test_plex_s_record_of_a_tautulli_play_is_that_play_and_says_it_was_finished():
    """Stopped at the credits: Tautulli says 80%, and Plex counted it watched.
    The episode's own key changed since (its file was replaced): its place in
    the show is what matches."""
    taut = [_t('movie', '100', T0, 80),
            _t('episode', '901', T0 + DAY, 70, show='200', season=1, episode=1, user='900')]
    plex = [_p('movie', '100', T0 + 2000),
            _p('episode', '951', T0 + DAY + 2300, show='200', season=1, episode=1, user='1')]
    got = _plays(TCFG, taut, plex)
    assert [(p['src'], p['key'], p['pct']) for p in got['plays']] == \
        [('tautulli', '100', 100), ('tautulli', '901', 100)]
    assert got['plex_only'] == 0 and got['plex_unmatched'] == 0
    # A Tautulli play Plex has no view of keeps its own percentage.
    got = _plays(TCFG, taut, [])
    assert [p['pct'] for p in got['plays']] == [80, 70]


def test_a_view_only_plex_has_is_added_and_joins_its_season():
    """Tautulli was down that week: only Plex recorded the season. The job
    reads both and says how many matched plays only Plex had."""
    plex = [_p('episode', '951', T0 + 7 * DAY, show='200', season=1, episode=1),
            _p('episode', '952', T0 + 8 * DAY, show='200', season=1, episode=2)]
    taut = [_t('movie', '100', T0)]
    phase = lambda *a: None
    with patch('app.db_load_file_results', return_value=_row()), \
            patch('app.db_get_meta', return_value={'id': 'gen1'}), \
            patch('app.fetch_arr_all_titles_result', return_value=(TITLES, [])), \
            patch('arr.fetch_arr_tag_labels', return_value={}), \
            patch('watch.library', return_value=LIB), \
            patch.object(watch._tautulli, 'history', return_value=taut), \
            patch.object(watch._plex, 'history', return_value=plex), \
            patch('app.sources.list_torrents_detailed', return_value=([], {})), \
            patch('app.db_load_upload_points', return_value=[]):
        out = app._prune_build(dict(TCFG), phase)
    w = out['watch']
    assert w['sources'] == ['tautulli', 'plex'] and w['source'] == 'tautulli'
    assert w['joined'] == 3 and w['joined_plex'] == 2 and w['plex_only'] == 2
    assert out['units'][1]['plays'] == [[37, 100, 1], [38, 100, 2]]
    assert out['units'][0]['plays'] == [[30, 100, None]]


def test_a_show_plex_keyed_again_joins_once_through_plex_s_own_history():
    """The show was removed and added again: Tautulli's play names its old key,
    which Plex no longer lists, and Plex's own history the new one. The season
    gets the play once, and the old key's play is still counted as unjoined."""
    taut = [_t('episode', '901', T0, show='777', season=1, episode=1)]
    plex = [_p('episode', '951', T0 + 2000, show='200', season=1, episode=1)]
    got = _plays(TCFG, taut, plex)
    assert got['plex_only'] == 1
    per, counts = _join(plays=got['plays'])
    assert per[1]['plays'] == [[30, 100, 1]]
    assert counts['joined'] == 1 and counts['joined_plex'] == 1 and counts['unjoined'] == 1


def test_two_people_watching_together_are_two_plays_and_teach_no_account():
    taut = [_t('movie', '100', T0, user='900'), _t('movie', '100', T0 + 60, user='901')]
    plex = [_p('movie', '100', T0 + 2000, user='1'), _p('movie', '100', T0 + 2050, user='7')]
    rows, added, viewer_of = watch.merge_plays(taut, plex)
    assert len(rows) == 2 and added == [] and viewer_of == {}


def test_a_second_view_inside_one_play_is_a_play_of_its_own():
    """Grouped by Tautulli into one row, watched twice by Plex's count."""
    taut = [_t('movie', '100', T0, until=T0 + 9000)]
    plex = [_p('movie', '100', T0 + 3000), _p('movie', '100', T0 + 8500)]
    rows, added, _ = watch.merge_plays(taut, plex)
    assert len(rows) == 1 and [p['at'] for p in added] == [T0 + 8500]


def test_a_view_outside_every_play_of_the_item_is_added():
    taut = [_t('movie', '100', T0)]                         # stopped 40 minutes in
    rows, added, _ = watch.merge_plays(taut, [_p('movie', '100', T0 + 2400 + 3601),
                                               _p('movie', '100', T0 - 3601),
                                               _p('movie', '101', T0 + 100)])
    assert len(added) == 3
    # With no stop time, a play is taken to have run NO_STOP_SPAN.
    taut = [_t('movie', '100', T0, until=0)]
    _rows, added, _ = watch.merge_plays(taut, [_p('movie', '100', T0 + watch.NO_STOP_SPAN)])
    assert added == []


def test_plays_only_plex_has_follow_the_picks_through_the_accounts_both_recorded():
    """Plex numbers the owner 1, Tautulli by plex.tv: the views both recorded say
    who is who. An account no view matched is counted, and said so: leaving its
    plays out would read titles as less watched, the direction that deletes."""
    taut = [_t('movie', '100', T0, user='900'), _t('movie', '101', T0 + DAY, user='901')]
    plex = [_p('movie', '100', T0 + 2000, user='1'), _p('movie', '101', T0 + DAY + 2000, user='7'),
            _p('movie', '102', T0 + 9 * DAY, user='1'),      # Tautulli down: the owner's
            _p('movie', '103', T0 + 9 * DAY, user='7'),      # the guest's
            _p('movie', '104', T0 + 9 * DAY, user='8')]      # never seen by Tautulli
    _rows, _added, viewer_of = watch.merge_plays(taut, plex)
    assert viewer_of == {'1': '900', '7': '901'}
    got = _plays(dict(TCFG, PRUNE_WATCH_USERS=['t:900']), taut, plex)
    assert sorted(p['key'] for p in got['plays']) == ['100', '102', '104']
    assert got['plex_only'] == 2 and got['plex_unmatched'] == 1
    got = _plays(TCFG, taut, plex)
    assert got['plex_only'] == 3 and got['plex_unmatched'] == 0, 'everyone: nothing to match'


def test_either_history_failing_fails_the_watch():
    """A play Tautulli has and Plex doesn't (one stopped part way) is missing
    without it, and a started show reads never watched: both must answer."""
    with patch.object(watch._tautulli, 'history', return_value=[]), \
            patch.object(watch._plex, 'history', side_effect=_plex.PlexError('Plex answered HTTP 500')):
        with pytest.raises(watch.WatchError):
            watch.plays(TCFG)
    with patch.object(watch._tautulli, 'history', side_effect=_tautulli.TautulliError('down')), \
            patch.object(watch._plex, 'history', return_value=[]):
        with pytest.raises(watch.WatchError):
            watch.plays(TCFG)


def test_without_tautulli_the_plays_are_plex_s_alone():
    with patch.object(watch._tautulli, 'history', side_effect=AssertionError('asked')), \
            patch.object(watch._plex, 'history', return_value=[_p('movie', '100', T0, user='1')]):
        got = watch.plays(dict(CFG, PRUNE_WATCH_USERS=['p:1']))
    assert got['sources'] == ['plex'] and len(got['plays']) == 1 and got['plex_only'] == 0


# ── The job ─────────────────────────────────────────────────────────────────

@pytest.fixture
def _no_job():
    app._prune_job['job'] = None
    yield
    app._prune_job['job'] = None


def _client_get(path):
    with patch('app._is_local_client', return_value=True):
        return app.app.test_client().get(path)


def _meta(gen):
    return lambda key, default=None: {'id': gen} if key == 'audit_generation' else default


def _wait(path='/api/workflows/prune'):
    for _ in range(200):
        body = _client_get(path).get_json()
        if body.get('state') != 'running':
            return body
        time.sleep(0.01)
    raise AssertionError('the job never finished')


def test_the_job_builds_once_and_serves_its_answer(_no_job):
    calls = []

    def build(cfg, phase, ctx):
        calls.append(1)
        phase('plex', 3, 10)
        return {'status': 'success', 'enabled': True, 'units': []}
    with patch('app.db_load_config', return_value=dict(CFG)), \
            patch('app.db_get_meta', side_effect=_meta('gen1')), \
            patch('app._prune_build', side_effect=build):
        first = _client_get('/api/workflows/prune').get_json()
        assert first['state'] == 'running'
        done = _wait()
        again = _client_get('/api/workflows/prune').get_json()
    assert done['state'] == 'done' and done['units'] == [] and again == done
    assert len(calls) == 1


def test_a_new_scan_builds_it_again(_no_job):
    built = []
    with patch('app.db_load_config', return_value=dict(CFG)), \
            patch('app._prune_build', side_effect=lambda c, p, ctx: built.append(1) or {'units': []}):
        with patch('app.db_get_meta', side_effect=_meta('gen1')):
            _wait()
            _wait()
        assert len(built) == 1
        with patch('app.db_get_meta', side_effect=_meta('gen2')):
            _wait()
    assert len(built) == 2


def test_a_failed_job_answers_502_until_retried(_no_job):
    with patch('app.db_load_config', return_value=dict(CFG)), \
            patch('app.db_get_meta', return_value={'id': 'gen1'}), \
            patch('app._prune_build', side_effect=RuntimeError('boom')):
        body = _wait()
        assert body['state'] == 'error' and 'RuntimeError' in body['message']
        assert _client_get('/api/workflows/prune').status_code == 502
        assert _client_get('/api/workflows/prune?retry=1').get_json()['state'] == 'running'


def test_the_build_says_prune_is_off_or_waiting_for_a_scan():
    phase = lambda *a: None
    assert app._prune_build({}, phase) == {'status': 'success', 'enabled': False}
    with patch('app.db_load_file_results', return_value=[]):
        assert app._prune_build(dict(CFG), phase)['unavailable'] == 'no_scan'
    with patch('app.db_load_file_results', return_value={'version': 1, 'enabled': False}):
        assert app._prune_build(dict(CFG), phase)['unavailable'] == 'no_scan'
    with patch('app.db_load_file_results',
               return_value={'version': 1, 'enabled': True, 'unavailable': 'arr_unreachable'}):
        assert app._prune_build(dict(CFG), phase)['unavailable'] == 'arr_unreachable'


def test_the_build_joins_everything_and_says_what_it_could_not_ask():
    phase = lambda *a: None
    with patch('app.db_load_file_results', return_value=_row()), \
            patch('app.db_get_meta', return_value={'id': 'gen1'}), \
            patch('app.fetch_arr_all_titles_result', return_value=(TITLES, [])), \
            patch('arr.fetch_arr_tag_labels', return_value={'radarr': {3: 'keep'}}), \
            patch('watch.library', return_value=LIB), \
            patch('watch.plays', return_value={'sources': ['plex'], 'viewers': 'all',
                                               'plays': [_play('movie', '100', 10 * DAY)],
                                               'plex_only': 0, 'plex_unmatched': 0}), \
            patch('app.sources.list_torrents_detailed',
                  side_effect=sources.SourceConnectionError('down')), \
            patch('app.db_load_upload_points', return_value=[]):
        out = app._prune_build(dict(CFG), phase)
    assert out['watch']['ok'] and out['watch']['joined'] == 1 and out['watch']['first_play'] == 10
    assert out['watch']['movies_placed'] == 1 and out['watch']['shows_placed'] == 1
    assert out['torrents'] == {'ok': False, 'message': 'The torrent client could not be listed'}
    assert out['units'][0]['kept'] == 'tag' and out['units'][0]['plays'] == [[10, 100, None]]
    assert all(r.get('unknown') for g in out['groups'] for r in g['regs'])
    assert out['uploads']['estimated'] is False, 'nothing to estimate from'
    assert out['trackers'] == ['a.example', 'b.example']


def test_a_plex_that_did_not_answer_leaves_every_unit_unknown():
    phase = lambda *a: None
    with patch('app.db_load_file_results', return_value=_row()), \
            patch('app.db_get_meta', return_value={'id': 'gen1'}), \
            patch('app.fetch_arr_all_titles_result', return_value=(TITLES, [])), \
            patch('arr.fetch_arr_tag_labels', return_value={}), \
            patch('watch.library', side_effect=_plex.PlexError('Plex refused the token (401)')), \
            patch('app.sources.list_torrents_detailed', return_value=([], {})), \
            patch('app.db_load_upload_points', return_value=[]):
        out = app._prune_build(dict(CFG), phase)
    assert out['watch'] == {'source': 'plex', 'ok': False,
                            'message': 'Plex refused the token (401)'}
    assert out['uploads']['estimated'] is True
    assert all(u['in_plex'] is None for u in out['units'])
