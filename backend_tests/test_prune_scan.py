"""Prune's scan half (PRUNE, prompts/active/PRUNE.md §3 P3–P7).

What the scan records for the Prune page: which torrent registrations share a
file (`ClaimGroups`, P4), each library file's arr unit (`UnitIndex`, P5), the
compact `prune` row built from both (P3), and one upload point a day per
registration (P7). All of it runs only when Prune is on (Plex configured), so
a scan with it off is the scan it was: `fetch_file_map` isn't handed `claims`,
the arrs are asked as before, and no point is written.

The end-to-end tests drive `run_audit_process` over real directories into a
real SQLite file, as `test_publish_atomicity.py` does, because the row's
figures come from inode facts (links, second paths, copies) that a hand-built
inode map could get wrong in the same way as the code.
"""

import base64
import os
import random
import sqlite3
from array import array
from contextlib import ExitStack
from datetime import date, timedelta
from unittest.mock import patch

import pytest

import app
import arr
import audit
import db
import prune
import sources
from sources import _qbit, _qui
from backend_tests.test_publish_atomicity import real_db, stored
from backend_tests.test_registration_identity import (
    CFG as QUI_CFG, H, NAME, SP1, _Qui, torrent as qui_torrent)


# ═════════════════════════════════════════════════════════════════════════════
# ClaimGroups
# ═════════════════════════════════════════════════════════════════════════════

def test_a_registration_is_added_once_and_keeps_its_first_figures():
    c = prune.ClaimGroups()
    assert c.add('a', 50, ['t.example']) == 0
    assert c.add('a', 999, ['other']) == 0
    assert len(c) == 1 and c.uploaded[0] == 50 and c.hosts[0] == ['t.example']


def test_an_upload_that_is_not_a_number_reads_as_none_uploaded():
    c = prune.ClaimGroups()
    for i, bad in enumerate((None, 'x', -5, float('inf'))):
        c.add(f'k{i}', bad, None)
    assert list(c.uploaded) == [0, 0, 0, 0]


def test_last_activity_is_kept_only_when_asked_for():
    """P14: only the scan that takes the baseline keeps last activity."""
    c = prune.ClaimGroups()
    c.add('a', 1, ())
    c.note_last('a', 1_765_000_000)
    assert c.last is None
    c = prune.ClaimGroups(track_last=True)
    for i, v in enumerate((1_765_000_000, None, 'x', -1, 0, float('inf'))):
        c.add(f'k{i}', 1, ())
        c.note_last(f'k{i}', v)
    c.note_last('k0', 5)                        # a repeat keeps its first reading
    c.note_last('never', 5)                     # a key never added is ignored
    assert list(c.last) == [1_765_000_000, 0, 0, 0, 0, 0]
    assert prune.last_activity_map(c) == {prune.stable_hash('k0'): 1_765_000_000}
    # A registration added without a reading is 0, and the rest stay in place.
    c = prune.ClaimGroups(track_last=True)
    for k in 'abc':
        c.add(k, 1, ())
    c.note_last('c', 9)
    assert list(c.last) == [0, 0, 9]


def test_union_joins_groups_and_the_first_listed_roots_them():
    c = prune.ClaimGroups()
    for k in 'abcde':
        c.add(k, 0, ())
    c.union('d', 'e')
    c.union('e', 'b')
    c.union('c', 'c')
    assert c.root_of('e') == c.root_of('d') == c.root_of('b') == c.index_of('b')
    assert c.root_of('a') == 0 and c.root_of('c') == 2


def test_a_key_never_listed_joins_nothing():
    c = prune.ClaimGroups()
    c.add('a', 0, ())
    c.union('a', 'ghost')
    c.union('ghost', 'other')
    assert len(c) == 1 and c.root_of('a') == 0 and c.root_of('ghost') is None


# ═════════════════════════════════════════════════════════════════════════════
# The sources fill it: a path two registrations claim
# ═════════════════════════════════════════════════════════════════════════════

class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _QbitClient:
    """qbit with a file list per hash, so two torrents can list one path."""
    def __init__(self, torrents, files):
        self._torrents, self._files = torrents, files

    def auth_log_in(self):
        return True

    def torrents_info(self, torrent_hashes=None, **kw):
        return list(self._torrents)

    def torrents_trackers(self, torrent_hash=None):
        return [_Obj(url='https://t.example/announce', status=2, msg='')]

    def torrents_files(self, torrent_hash=None):
        return [_Obj(name=n, priority=1) for n in self._files[torrent_hash]]


def _qbit_torrent(h, name, uploaded):
    save = '/data/torrents/movies'
    return _Obj(hash=h, name=name, save_path=save, size=10, state='uploading',
                uploaded=uploaded, category='movies', seeding_time=3600, progress=1.0,
                completion_on=1789000000, content_path=f'{save}/{name}')


QB_CFG = {'QB_HOST': 'http://localhost:8080', 'QB_USER': 'u', 'QB_PASS': 'p',
          'LOCAL_PATH': '/data/torrents', 'REMOTE_PATH': '/data/torrents'}


def _qbit_map(claims=None):
    a, b, c = 'a' * 40, 'b' * 40, 'c' * 40
    torrents = [_qbit_torrent(a, 'Film', 70), _qbit_torrent(b, 'Film', 30),
                _qbit_torrent(c, 'Other', 5)]
    files = {a: ['Film/film.mkv'], b: ['Film/film.mkv', 'Film/film.nfo'], c: ['Other/o.mkv']}
    with patch.object(_qbit.qbittorrentapi, 'Client', return_value=_QbitClient(torrents, files)):
        out = _qbit.fetch_file_map(QB_CFG, claims=claims) if claims is not None \
            else _qbit.fetch_file_map(QB_CFG)
    return out, (a, b, c)


def test_qbit_joins_two_torrents_that_claim_one_path():
    claims = prune.ClaimGroups()
    _, (a, b, c) = _qbit_map(claims)
    assert sorted(claims.keys) == sorted([a, b, c])
    assert claims.root_of(a) == claims.root_of(b) != claims.root_of(c)
    assert claims.uploaded[claims.index_of(a)] == 70
    assert claims.uploaded[claims.index_of(b)] == 30


def test_qbit_answers_the_same_file_map_with_claims_or_without():
    with_claims, _ = _qbit_map(prune.ClaimGroups())
    without, _ = _qbit_map()
    assert with_claims[0] == without[0]
    assert with_claims[3] == without[3]


def _qbit_last(track_last):
    """qbit's claims over one torrent whose last activity counts its reads."""
    class _T(_Obj):
        reads = 0

        @property
        def last_activity(self):
            _T.reads += 1
            return self._last
    a = 'a' * 40
    t = _T(**vars(_qbit_torrent(a, 'Film', 70)), _last=1_765_000_000)
    claims = prune.ClaimGroups(track_last=track_last)
    with patch.object(_qbit.qbittorrentapi, 'Client',
                      return_value=_QbitClient([t], {a: ['Film/film.mkv']})):
        _qbit.fetch_file_map(QB_CFG, claims=claims)
    return claims, _T.reads


def test_qbit_reads_last_activity_only_for_the_baseline():
    claims, reads = _qbit_last(True)
    assert list(claims.last) == [1_765_000_000] and reads == 1
    claims, reads = _qbit_last(False)
    assert claims.last is None and reads == 0


@pytest.fixture
def _fresh_qui():
    _qui._forget_detail_listings()
    yield
    _qui._forget_detail_listings()


def test_qui_joins_one_hash_registered_on_two_instances_at_one_path(_fresh_qui):
    sess = _Qui({1: [qui_torrent(save_path=SP1, uploaded=50)],
                 2: [qui_torrent(save_path=SP1, uploaded=70)]},
                files={(1, H): [f'{NAME}/f.mkv'], (2, H): [f'{NAME}/f.mkv']})
    claims = prune.ClaimGroups()
    with patch.object(_qui, '_session', return_value=sess):
        _qui.fetch_file_map(QUI_CFG, claims=claims)
    k1, k2 = sources.registration_key(1, H), sources.registration_key(2, H)
    assert sorted(claims.keys) == sorted([k1, k2])
    assert claims.root_of(k1) == claims.root_of(k2)
    assert claims.uploaded[claims.index_of(k2)] == 70


def test_qui_reads_last_activity_only_for_the_baseline(_fresh_qui):
    t = dict(qui_torrent(save_path=SP1, uploaded=50), lastActivity=1_765_000_000)
    for track, want in ((True, [1_765_000_000]), (False, None)):
        _qui._forget_detail_listings()
        sess = _Qui({1: [dict(t)]}, files={(1, H): [f'{NAME}/f.mkv']})
        claims = prune.ClaimGroups(track_last=track)
        with patch.object(_qui, '_session', return_value=sess):
            _qui.fetch_file_map(QUI_CFG, claims=claims)
        assert (None if claims.last is None else list(claims.last)) == want


def test_qui_keeps_two_save_paths_apart(_fresh_qui):
    """One hash at two save paths shares no file on disk: two groups."""
    sess = _Qui({1: [qui_torrent(save_path=SP1, uploaded=50)],
                 2: [qui_torrent(save_path='/data/torrents/cross', uploaded=70)]},
                files={(1, H): [f'{NAME}/f.mkv'], (2, H): [f'{NAME}/f.mkv']})
    claims = prune.ClaimGroups()
    with patch.object(_qui, '_session', return_value=sess):
        _qui.fetch_file_map(QUI_CFG, claims=claims)
    k1, k2 = sources.registration_key(1, H), sources.registration_key(2, H)
    assert claims.root_of(k1) != claims.root_of(k2)


def test_the_dispatcher_hands_claims_on():
    seen = {}

    def fake(cfg, unresolved_roots=None, fallback_roots=None, save_scope=None, claims=None):
        seen['claims'] = claims
        return {}, [], {}, sources.new_source_report('qbit')
    c = prune.ClaimGroups()
    with patch.object(sources, '_qbit_fetch_file_map', side_effect=fake):
        sources.fetch_file_map({'TORRENT_SOURCE': 'qbit'}, claims=c)
    assert seen['claims'] is c


# ═════════════════════════════════════════════════════════════════════════════
# Units
# ═════════════════════════════════════════════════════════════════════════════

def test_sorted_hashes_find_every_hash_and_nothing_else():
    rng = random.Random(7)
    hashes = [rng.randrange(-2 ** 63, 2 ** 63) for _ in range(5000)]
    hashes += [-2 ** 63, 2 ** 63 - 1, 0, -1]
    hashes = list(dict.fromkeys(hashes))
    values = list(range(len(hashes)))
    sh = prune.SortedHashes.from_pairs(hashes, values)
    for h, v in zip(hashes, values):
        assert sh.get(h) == v
    taken = set(hashes)
    for _ in range(2000):
        x = rng.randrange(-2 ** 63, 2 ** 63)
        if x not in taken:
            assert sh.get(x) is None
    assert prune.SortedHashes.from_pairs([], []).get(5) is None


def test_a_unit_keeps_its_newest_added_date_and_a_movie_its_stable_hash():
    u = prune.UnitIndex()
    son, rad = ('sonarr', 'sonarr'), ('radarr', 'radarr')
    u.add('/m/tv/S/Season 1/e1.mkv', son, 5, 1, '2024-01-02T00:00:00Z')
    u.add('/m/tv/S/Season 1/e2.mkv', son, 5, 1, '2024-03-01T00:00:00Z')
    u.add('/m/tv/S/Season 1/e3.mkv', son, 5, 1, '')
    u.add('/m/movies/F/f.mkv', rad, 9, None, None)
    u.freeze()
    assert len(u) == 2
    assert u.units == [('sonarr', 'sonarr', 5, 1), ('radarr', 'radarr', 9, None)]
    assert u.added == ['2024-03-01T00:00:00Z', '']
    assert u.unit_of('/m/tv/S/Season 1/e3.mkv') == 0
    assert u.unit_of('/m/movies/F/f.mkv') == 1
    assert u.unit_of('/m/movies/F/other.mkv') is None
    assert u.by_stable.get(prune.stable_hash('/m/movies/F/f.mkv')) == 1
    # An episode joins by its show's folder (P6), so it's never in the join.
    assert u.by_stable.get(prune.stable_hash('/m/tv/S/Season 1/e1.mkv')) is None
    assert len(u.by_stable) == 1 and len(u.by_hash) == 4


def test_a_unit_seen_again_out_of_order_keeps_its_code():
    """`add` reuses the last unit's code; anything else goes through the dict,
    so interleaved series, seasons, connections and an equal head that isn't the
    same object all land on the unit they name."""
    u = prune.UnitIndex()
    a, a2, b = ('s1', 'sonarr'), ('s1', 'sonarr'), ('s2', 'sonarr')
    seq = [(a, 5, 1), (a, 5, 2), (a, 5, 1), (b, 5, 1), (a2, 5, 1), (a, 6, 1), (a, 5, 2), (b, 5, 1),
           (('r', 'radarr'), 5, None), (a, 5, None)]
    for i, (head, arr_id, season) in enumerate(seq):
        u.add(f'/m/{i}.mkv', head, arr_id, season, f'2024-01-{i + 1:02d}T00:00:00Z')
    u.freeze()
    want = {}
    for i, (head, arr_id, season) in enumerate(seq):
        want.setdefault(head + (arr_id, season), []).append(i)
    assert u.units == list(want)
    for code, (unit, files) in enumerate(want.items()):
        assert u.added[code] == f'2024-01-{files[-1] + 1:02d}T00:00:00Z'
        for i in files:
            assert u.unit_of(f'/m/{i}.mkv') == code
    # Only the Radarr connection's file is a movie, whatever a season says.
    assert len(u.by_stable) == 1
    assert u.by_stable.get(prune.stable_hash('/m/8.mkv')) == u.unit_of('/m/8.mkv')


def test_the_stable_hash_is_the_same_in_every_process():
    """The page joins a Plex file by it after a restart, so it's never `hash()`."""
    assert prune.stable_hash('/data/media/movies/A (2001)/A.mkv') == \
        int.from_bytes(__import__('hashlib').blake2b(
            b'/data/media/movies/A (2001)/A.mkv', digest_size=8).digest(), 'little', signed=True)


_RADARR = {'id': 'radarr', 'service': 'radarr', 'base_url': 'http://radarr:7878', 'api_key': 'k',
           'media_path': '/movies', 'local_media_path': '/data/media/movies'}
_SONARR = {'id': 'sonarr', 'service': 'sonarr', 'base_url': 'http://sonarr:8989', 'api_key': 'k'}


def _no_cache():
    return patch.dict(arr._arr_media_index_cache, {}, clear=True)


def test_the_arr_ask_fills_units_with_sonarr_s_own_season():
    series = [{'id': 4, 'title': 'S'}]

    def get(_base, _key, url, timeout=None):
        if url == '/api/v3/series':
            return series
        if url.startswith('/api/v3/episodefile'):
            return [{'id': 1, 'path': '/data/media/tv/S/Season 1/S.S01E01.mkv', 'seasonNumber': 1,
                     'dateAdded': '2024-01-01T00:00:00Z'},
                    {'id': 2, 'path': '/data/media/tv/S/Specials/S.S00E01.mkv', 'seasonNumber': 0,
                     'dateAdded': '2024-02-01T00:00:00Z'}]
        raise AssertionError(url)
    units = prune.UnitIndex()
    with _no_cache(), patch('arr._arr_get', side_effect=get):
        paths, check = arr.fetch_arr_managed_paths(
            {'MEDIA_PATH': '/data/media', 'ARR_CONNECTIONS': [_SONARR]}, units=units)
    assert check == 'ok' and len(paths) == 2
    assert sorted(units.units) == [('sonarr', 'sonarr', 4, 0), ('sonarr', 'sonarr', 4, 1)]
    assert units.units[units.unit_of('/data/media/tv/S/Season 1/S.S01E01.mkv')] == \
        ('sonarr', 'sonarr', 4, 1)


def test_the_arr_ask_maps_a_radarr_path_and_keys_it_as_the_stamp_does():
    movies = [{'id': 9, 'title': 'A', 'movieFile': {'id': 1, 'path': '/movies/A (2001)/A.mkv',
                                                    'dateAdded': '2023-05-01T00:00:00Z'}},
              {'id': 10, 'title': 'B', 'movieFile': {}}]
    units = prune.UnitIndex()
    with _no_cache(), patch('arr._arr_get', return_value=movies):
        paths, check = arr.fetch_arr_managed_paths(
            {'MEDIA_PATH': '/data/media', 'ARR_CONNECTIONS': [_RADARR]}, units=units)
    assert check == 'ok'
    assert units.units == [('radarr', 'radarr', 9, None)]
    assert units.unit_of('/data/media/movies/A (2001)/A.mkv') == 0


def test_with_units_a_fresh_cached_snapshot_is_not_enough():
    """The snapshot carries no `dateAdded` and no unit, so the arrs are asked."""
    snap = (arr.time.monotonic(), [{'path': '/data/media/movies/A/a.mkv'}], (), {})
    asked = []
    with patch.dict(arr._arr_media_index_cache, {'snapshot': snap}, clear=True), \
            patch('arr._arr_get', side_effect=lambda *a, **k: asked.append(a) or []):
        arr.fetch_arr_managed_paths({'ARR_CONNECTIONS': [_RADARR]}, units=prune.UnitIndex())
    assert asked


def test_a_failed_arr_leaves_units_unfrozen_and_answers_unreachable():
    units = prune.UnitIndex()
    with _no_cache(), patch('arr._arr_get', side_effect=RuntimeError('down')):
        paths, check = arr.fetch_arr_managed_paths({'ARR_CONNECTIONS': [_RADARR]}, units=units)
    assert (paths, check) == (None, 'unreachable') and units.by_hash is None


# ═════════════════════════════════════════════════════════════════════════════
# A real scan with Prune on
# ═════════════════════════════════════════════════════════════════════════════

MOVIE = ('radarr', 'radarr', 9, None)
S1, S2 = ('sonarr', 'sonarr', 4, 1), ('sonarr', 'sonarr', 4, 2)
LONE = ('radarr', 'radarr', 11, None)
HELD = ('radarr', 'radarr', 12, None)
COPY = ('radarr', 'radarr', 13, None)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _library(tmp_path):
    """Two roots: a movie cross-seeded by a distinct hardlink, a two-season
    pack, an unseeded movie, a movie with a second library link, and a movie
    whose library file is a copy of a torrent file."""
    t, m = tmp_path / 'torrents', tmp_path / 'media'
    # The movie: two torrents, two paths, one inode, linked into the library.
    _write(t / 'movies' / 'Film' / 'film.mkv', b'F' * 1000)
    (t / 'cross' / 'Film').mkdir(parents=True)
    os.link(t / 'movies' / 'Film' / 'film.mkv', t / 'cross' / 'Film' / 'film.mkv')
    (m / 'movies' / 'Film (2001)').mkdir(parents=True)
    os.link(t / 'movies' / 'Film' / 'film.mkv', m / 'movies' / 'Film (2001)' / 'Film.mkv')
    _write(t / 'movies' / 'Film' / 'film.nfo', b'n' * 7)          # freed with the torrent
    # The pack: one torrent, two seasons.
    for s, size in ((1, 300), (2, 400)):
        _write(t / 'tv' / 'Pack' / f'S0{s}E01.mkv', bytes([48 + s]) * size)
        (m / 'tv' / 'Show' / f'Season {s}').mkdir(parents=True, exist_ok=True)
        os.link(t / 'tv' / 'Pack' / f'S0{s}E01.mkv', m / 'tv' / 'Show' / f'Season {s}' / f'S0{s}E01.mkv')
    # Unseeded.
    _write(m / 'movies' / 'Lone (2010)' / 'Lone.mkv', b'L' * 250)
    # Seeded, and a second library link the delete wouldn't free.
    _write(t / 'movies' / 'Held' / 'held.mkv', b'H' * 222)
    (m / 'movies' / 'Held (2012)').mkdir(parents=True)
    os.link(t / 'movies' / 'Held' / 'held.mkv', m / 'movies' / 'Held (2012)' / 'Held.mkv')
    os.link(t / 'movies' / 'Held' / 'held.mkv', m / 'movies' / 'Held (2012)' / 'Held.copy.mkv')
    # A copy: the same bytes on two inodes.
    _write(t / 'movies' / 'Copy' / 'copy.mkv', b'C' * 333)
    _write(m / 'movies' / 'Copy (2013)' / 'Copy.mkv', b'C' * 333)
    return t, m


# Each registration's last activity as the client gives it; B gives none.
LAST = {'A': 1_765_000_000, 'P': 1_765_100_000, 'K': 1_700_000_000, 'C': 1_765_200_000}


def _file_map(t, claims):
    """What the client says: the movie on two hashes (two paths), the pack, Held, Copy."""
    report = sources.new_source_report('qbit')
    report['instances_total'] = report['instances_ok'] = 1
    fmap = {}
    regs = {'A': ('movies/Film', 'a.example', 500), 'B': ('cross/Film', 'b.example', 20),
            'P': ('tv/Pack', 'a.example', 900), 'K': ('movies/Held', 'b.example', 1),
            'C': ('movies/Copy', 'a.example', 3)}
    for h, (folder, host, up) in regs.items():
        if claims is not None:
            claims.add(h, up, [host])
            if claims.last is not None:
                claims.note_last(h, LAST.get(h))
        for f in os.listdir(t / folder):
            fmap[os.path.join(str(t), *folder.split('/'), f)] = {
                'status': 'Seeding', 'trackers': {host}, 'hash': h, 'instance_id': None,
                'tracker_health': 'working', 'tracker_msg': ''}
    report['torrent_count'] = len(regs)
    report['file_map_size'] = len(fmap)
    return fmap, ['a.example', 'b.example'], {'_instance_count': 1}, report


def _arr_answer(m):
    files = [
        (m / 'movies' / 'Film (2001)' / 'Film.mkv', MOVIE, '2020-01-01T00:00:00Z'),
        (m / 'tv' / 'Show' / 'Season 1' / 'S01E01.mkv', S1, '2021-01-01T00:00:00Z'),
        (m / 'tv' / 'Show' / 'Season 2' / 'S02E01.mkv', S2, '2021-02-01T00:00:00Z'),
        (m / 'movies' / 'Lone (2010)' / 'Lone.mkv', LONE, ''),
        (m / 'movies' / 'Held (2012)' / 'Held.mkv', HELD, '2022-01-01T00:00:00Z'),
        (m / 'movies' / 'Copy (2013)' / 'Copy.mkv', COPY, '2022-01-01T00:00:00Z'),
    ]

    def fetch(cfg, units=None):
        paths = arr.ManagedPaths()
        for p, unit, added in files:
            key = arr.media_path_key(str(p))
            paths.add_key(key)
            if units is not None:
                units.add(key, tuple(unit[:2]), unit[2], unit[3], added)
        paths.freeze()
        if units is not None:
            units.freeze()
        return paths, 'ok'
    return fetch, files


def _cfg(t, m, plex=True):
    cfg = {'TORRENT_SOURCE': 'qbit', 'QB_HOST': 'http://qb', 'LOCAL_PATH': str(t),
           'MEDIA_PATH': str(m), 'REMOTE_PATH': str(t), 'OR_RATIO': 0.01, 'NI_RATIO': 0.01,
           'DUP_RATIO': 0.01, 'EXCLUSION_PATTERNS': [], 'ARR_CONNECTIONS': [_RADARR]}
    if plex:
        cfg.update(PLEX_URL='http://plex:32400', PLEX_TOKEN='tok')
    return cfg


def _scan(tmp_path, plex=True, extra=()):
    t, m = tmp_path / 'torrents', tmp_path / 'media'
    if not t.exists():
        _library(tmp_path)
    fetch_arrs, files = _arr_answer(m)
    seen = {}

    def file_map(cfg, unresolved_roots=None, fallback_roots=None, save_scope=None, **kw):
        seen['kw'] = kw
        return _file_map(t, kw.get('claims'))

    def ask(cfg, units=None):
        seen['units'] = units
        return fetch_arrs(cfg, units)
    with ExitStack() as stack:
        stack.enter_context(patch('audit.db_load_config', return_value=_cfg(t, m, plex)))
        stack.enter_context(patch('audit.sources.fetch_file_map', side_effect=file_map))
        stack.enter_context(patch('audit.fetch_arr_managed_paths', side_effect=ask))
        for ctx in extra:
            stack.enter_context(ctx)
        audit.run_audit_process('manual')
    return seen, files


def _points(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute('SELECT day, data FROM torrent_upload_points ORDER BY day').fetchall()
    finally:
        conn.close()


def _units_by_key(row):
    return {tuple(u[:4]): u for u in row['units']}


def test_the_row_merges_a_pack_s_seasons_and_counts_what_a_delete_frees(tmp_path):
    with real_db(tmp_path) as path:
        _scan(tmp_path)
        row = stored(path).get('prune') or _blob(path, 'prune')
    assert row['version'] == prune.PRUNE_ROW_VERSION and row['enabled'] is True
    u = _units_by_key(row)
    assert set(u) == {MOVIE, S1, S2, LONE, HELD, COPY}
    # [.., bytes, files, held, seeded, copies, added, group]
    assert u[MOVIE][4:9] == [1000, 1, 0, 1000, 0]
    assert u[S1][4:9] == [300, 1, 0, 300, 0] and u[S2][4:9] == [400, 1, 0, 400, 0]
    assert u[LONE][4:9] == [250, 1, 0, 0, 0]
    # Two library paths to one inode: the second is in no arr, so the unit's
    # delete leaves it holding the bytes.
    assert u[HELD][4:9] == [222, 1, 222, 222, 0]
    assert u[COPY][4] == 333 and u[COPY][7] == 0 and u[COPY][8] == 1
    assert u[S1][10] == u[S2][10], 'one pack holds both seasons'
    assert len({u[k][10] for k in u}) == 5
    assert u[MOVIE][9] == 1577836800 and u[LONE][9] is None
    group = row['groups'][u[MOVIE][10]]
    assert sorted(group[1]) == [['A', 'a.example'], ['B', 'b.example']], \
        'the distinct-hardlink cross-seed joins by the walk'
    assert group[2] == 7, "the .nfo only the torrent holds is freed with it"
    assert row['groups'][u[LONE][10]][1:] == [[], 0]
    assert row['groups'][u[S1][10]][1] == [['P', 'a.example']]


def test_the_join_finds_every_movie_file_by_its_stable_hash(tmp_path):
    """A Plex part joins its movie by file; an episode joins by its show's
    folder (P6), so no episode is in the join."""
    with real_db(tmp_path) as path:
        _, files = _scan(tmp_path)
        row = _blob(path, 'prune')
    hashes, idx = prune.row_join(row)
    movies = [f for f in files if f[1][1] == 'radarr']
    assert list(hashes) == sorted(hashes) and len(hashes) == len(movies) == 4
    for p, unit, _added in files:
        n = prune.sorted_lookup(hashes, idx, prune.stable_hash(arr.media_path_key(str(p))))
        if unit[1] == 'radarr':
            assert tuple(row['units'][n][:4]) == tuple(unit)
        else:
            assert n is None


def test_today_s_upload_point_is_written_once(tmp_path):
    with real_db(tmp_path) as path:
        _scan(tmp_path)
        first = _points(path)
        _scan(tmp_path)
        second = _points(path)
    assert len(first) == 1 and first == second
    assert first[0][0] == date.today().isoformat()
    point = prune.decode_point(first[0][1])
    assert point == {prune.stable_hash(k): v for k, v in
                     {'A': 500, 'B': 20, 'P': 900, 'K': 1, 'C': 3}.items()}


def test_with_prune_off_the_scan_is_the_scan_it_was(tmp_path):
    with real_db(tmp_path) as path:
        seen, _ = _scan(tmp_path, plex=False)
        row = _blob(path, 'prune')
        points = _points(path)
    assert seen['kw'] == {}, 'fetch_file_map is not handed claims'
    assert seen['units'] is None, 'the arrs are asked as before'
    assert row == {'version': prune.PRUNE_ROW_VERSION, 'enabled': False}
    assert points == []


def test_an_arr_that_did_not_answer_says_so_and_still_takes_the_point(tmp_path):
    def unreachable(cfg, units=None):
        return None, 'unreachable'
    with real_db(tmp_path) as path:
        _library(tmp_path)
        t, m = tmp_path / 'torrents', tmp_path / 'media'
        with patch('audit.db_load_config', return_value=_cfg(t, m)), \
                patch('audit.sources.fetch_file_map',
                      side_effect=lambda cfg, *a, **kw: _file_map(t, kw.get('claims'))), \
                patch('audit.fetch_arr_managed_paths', side_effect=unreachable):
            audit.run_audit_process('manual')
        row = _blob(path, 'prune')
        points = _points(path)
    assert row == {'version': prune.PRUNE_ROW_VERSION, 'enabled': True,
                   'unavailable': 'arr_unreachable'}
    assert len(points) == 1


def test_a_row_that_fails_to_build_never_fails_the_scan(tmp_path):
    boom = patch('audit.prune.build_prune_row', side_effect=RuntimeError('boom'))
    with real_db(tmp_path) as path:
        _scan(tmp_path, extra=[boom])
        row = _blob(path, 'prune')
        media = _blob(path, 'media')
    assert row['unavailable'] == 'error' and media


def test_a_pass_that_fails_never_fails_the_scan(tmp_path):
    """The inode pass is its own step, before the scan drops the map."""
    boom = patch('audit.prune.unit_sums', side_effect=RuntimeError('boom'))
    with real_db(tmp_path) as path:
        _scan(tmp_path, extra=[boom])
        row = _blob(path, 'prune')
        media = _blob(path, 'media')
        points = _points(path)
    assert row == {'version': prune.PRUNE_ROW_VERSION, 'enabled': True, 'unavailable': 'error'}
    assert media and len(points) == 1


def test_a_scan_after_the_day_s_first_hashes_no_totals(tmp_path):
    """Today's point is looked for before every registration is hashed."""
    with real_db(tmp_path) as path:
        _scan(tmp_path)
        spy = patch('audit.prune.current_totals', side_effect=prune.current_totals)
        with spy as m:
            _scan(tmp_path)
        assert m.call_count == 0
        assert len(_points(path)) == 1


def _baseline(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute('SELECT day, data FROM torrent_upload_baseline').fetchall()
    finally:
        conn.close()


def test_the_first_scan_takes_the_baseline_and_no_scan_after_reads_last_activity(tmp_path):
    with real_db(tmp_path) as path:
        seen, _ = _scan(tmp_path)
        assert seen['kw']['claims'].last is not None
        first = _baseline(path)
        spy = patch('audit.db_has_upload_baseline', side_effect=db.db_has_upload_baseline)
        with spy as m:
            seen, _ = _scan(tmp_path)
            assert seen['kw']['claims'].last is None, 'once stored, never asked for again'
            _scan(tmp_path)
        assert m.call_count == 1, 'and once known to be stored, never looked for again'
        assert _baseline(path) == first
    assert len(first) == 1 and first[0][0] == date.today().isoformat()
    assert prune.decode_point(first[0][1]) == {prune.stable_hash(k): v for k, v in LAST.items()}


def test_a_scan_after_points_were_taken_without_one_takes_the_baseline(tmp_path):
    """An install that ran Prune before P14: points, and no baseline."""
    with real_db(tmp_path) as path:
        old = (date.today() - timedelta(days=3)).isoformat()
        db.db_apply_upload_point({'write': {old: prune.encode_point({1: 5})}, 'delete': []})
        _scan(tmp_path)
        _scan(tmp_path)
        assert [d for d, _ in _points(path)] == [old, date.today().isoformat()]
        assert [d for d, _ in _baseline(path)] == [date.today().isoformat()]


def test_with_prune_off_no_baseline_is_taken(tmp_path):
    with real_db(tmp_path) as path:
        _scan(tmp_path, plex=False)
        assert _baseline(path) == []


def test_a_baseline_is_written_once_and_never_replaced(tmp_path):
    with real_db(tmp_path):
        assert not db.db_has_upload_baseline() and db.db_load_upload_baseline() is None
        db.db_apply_upload_point({'write': {}, 'delete': [], 'baseline': ('2026-01-02', b'a')})
        db.db_apply_upload_point({'write': {}, 'delete': [], 'baseline': ('2026-01-03', b'b')})
        assert db.db_has_upload_baseline()
        assert db.db_load_upload_baseline() == ('2026-01-02', b'a')


def _blob(path, tab):
    import json
    import zlib
    conn = sqlite3.connect(str(path))
    try:
        r = conn.execute('SELECT files_json FROM file_results WHERE tab = ?', (tab,)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    data = r[0]
    return json.loads(zlib.decompress(data).decode() if isinstance(data, (bytes, bytearray)) else data)


# ═════════════════════════════════════════════════════════════════════════════
# Upload points (P7)
# ═════════════════════════════════════════════════════════════════════════════

def _apply(store, plan):
    if plan is None:
        return
    for d in plan['delete']:
        store.pop(d, None)
    store.update(plan['write'])


def test_the_first_point_holds_every_registration_that_has_uploaded():
    plan = prune.plan_upload_point(date(2026, 1, 1), {1: 10, 2: 0, 3: 5}, [])
    assert plan['delete'] == []
    assert prune.decode_point(plan['write']['2026-01-01']) == {1: 10, 3: 5}


def test_a_later_point_holds_only_what_changed():
    first = prune.plan_upload_point(date(2026, 1, 1), {1: 10, 3: 5}, [])
    stored_ = list(first['write'].items())
    plan = prune.plan_upload_point(date(2026, 1, 2), {1: 10, 3: 9, 4: 1}, stored_)
    assert prune.decode_point(plan['write']['2026-01-02']) == {3: 9, 4: 1}


def test_a_day_that_has_its_point_writes_nothing():
    first = prune.plan_upload_point(date(2026, 1, 1), {1: 10}, [])
    assert prune.plan_upload_point(date(2026, 1, 1), {1: 99}, list(first['write'].items())) is None


def test_the_schedule_keeps_days_then_weeks_then_months():
    today = date(2026, 12, 13)
    days = {today - timedelta(days=n) for n in range(500)}
    kept = prune._kept_days(days, today)
    assert all(today - timedelta(days=n) in kept for n in range(15))
    weekly = [d for d in kept if 14 < (today - d).days <= 91]
    # A week's first day, and a month's (kept ahead of becoming the month's point).
    assert all(d.weekday() == 0 or d.day == 1 for d in weekly)
    assert len({d.isocalendar()[:2] for d in weekly if d.weekday() == 0}) == \
        len([d for d in weekly if d.weekday() == 0])
    monthly = [d for d in kept if 91 < (today - d).days <= 396]
    assert len({(d.year, d.month) for d in monthly}) == len(monthly)
    assert all(d.day == 1 for d in monthly)
    assert not any((today - d).days > 396 for d in kept)
    assert len(kept) < 45


def test_a_year_of_daily_points_answers_each_window_as_the_full_history_would():
    """Simulate 500 days: registrations come and go, upload some days, and one
    is removed and re-added (its total drops). Every day takes its point and
    thins the store. At the end, each window is checked against the true totals
    at the kept point the window starts from: thinning loses resolution, never
    upload."""
    rng = random.Random(3)
    start = date(2025, 6, 1)
    totals = {}
    history = {}             # day -> {key: total}
    store = {}
    for n in range(500):
        day = start + timedelta(days=n)
        if n % 9 == 0:
            totals[1000 + n] = 0                          # a new registration
        for k in list(totals):
            if rng.random() < 0.3:
                totals[k] += rng.randrange(1, 10 ** 9)
        if n % 37 == 5 and len(totals) > 3:
            del totals[rng.choice(sorted(totals))]        # removed
        if n == 250:
            k = min(totals)
            totals[k] = 7                                 # removed and re-added
        history[day] = dict(totals)
        _apply(store, prune.plan_upload_point(day, dict(totals), sorted(store.items())))
    today = start + timedelta(days=499)
    windows, first, est = prune.upload_windows(sorted(store.items()), dict(totals), today)
    assert not any(est.values()), 'without facts nothing is estimated'
    kept = sorted(date.fromisoformat(d) for d in store)
    assert first == kept[0].isoformat()
    assert len(store) < 45
    for w, got in windows.items():
        begin = max(today - timedelta(days=w), kept[0])
        at = max(d for d in kept if d <= begin)
        then = history[at]
        want = {k: (v - then.get(k, 0) if v >= then.get(k, 0) else v) for k, v in totals.items()}
        assert got == want, w


def test_a_window_over_no_history_is_empty_and_has_no_start():
    assert prune.upload_windows([], {1: 5}, date(2026, 1, 1)) == \
        ({w: {} for w in prune.UPLOAD_WINDOWS}, None, {w: set() for w in prune.UPLOAD_WINDOWS})


def test_a_window_longer_than_the_history_reads_from_its_first_day():
    p = prune.plan_upload_point(date(2026, 1, 10), {1: 100}, [])
    windows, first, _est = prune.upload_windows(list(p['write'].items()), {1: 160, 2: 9},
                                                date(2026, 1, 12), windows=(90,))
    assert first == '2026-01-10'
    assert windows[90] == {1: 60, 2: 9}


# ── Before the first point (P14) ────────────────────────────────────────────
#
# A window reaching back past the first point used to read "since" it. The
# client's own dates stand in: nothing after a torrent's last activity, which is
# a fact, and its lifetime average before that, which is an estimate.

E = prune.day_epoch
TODAY = date(2026, 3, 1)
FIRST = date(2026, 2, 1)                      # the first point's day


def _windows(v, live, facts, windows=(90, 30, 7)):
    """One registration (key 1) whose total at FIRST was `v`."""
    points = list(prune.plan_upload_point(FIRST, {1: v} if v else {}, [])['write'].items())
    return prune.upload_windows(points, {1: live}, TODAY, windows, facts={1: facts})


def test_before_the_first_point_the_upload_is_the_lifetime_average():
    added, last = E(date(2025, 11, 1)), E(date(2026, 2, 27))
    up, first, est = _windows(1000, 1500, (added, last, last))
    ws = E(TODAY - timedelta(days=90))
    c = int(1000 * (ws - added) / (E(FIRST) - added))
    assert first == '2026-02-01'
    assert up[90] == {1: 1500 - c} and 1 in est[90]
    assert up[7] == {1: 500} and not est[7], 'a window inside the history is measured'
    ws = E(TODAY - timedelta(days=30))
    assert up[30] == {1: 1500 - int(1000 * (ws - added) / (E(FIRST) - added))} and 1 in est[30]


def test_a_torrent_idle_before_the_first_point_is_exact_after_its_last_activity():
    """The baseline's reading (Jan 10) says when the upload before the first
    point stopped; the live one (Feb 20) only that the torrent woke after it."""
    added = E(date(2025, 11, 1))
    early, live_last = E(date(2026, 1, 10)), E(date(2026, 2, 20))
    up, _first, est = _windows(1000, 1300, (added, live_last, early))
    assert up[30] == {1: 300} and not est[30], 'none of the 1000 after Jan 10'
    ws = E(TODAY - timedelta(days=90))
    assert up[90] == {1: 1300 - int(1000 * (ws - added) / (early - added))} and 1 in est[90]
    # Without the baseline the same window can only be averaged up to the point.
    up, _first, est = _windows(1000, 1300, (added, live_last, live_last))
    assert up[30][1] > 300 and 1 in est[30]


def test_a_torrent_idle_since_before_a_window_uploaded_nothing_in_it():
    """A fact whatever the points say: a kept point can start days before the
    window, and its upload since would have counted."""
    added, last = E(date(2025, 6, 1)), E(date(2026, 2, 10))
    up, _first, est = _windows(1000, 1300, (added, last, last))
    assert up[7] == {1: 0} and not est[7]
    up, _first, _est = prune.upload_windows(
        list(prune.plan_upload_point(FIRST, {1: 1000}, [])['write'].items()),
        {1: 1300}, TODAY, (7,))
    assert up[7] == {1: 300}, 'the points alone count the upload before the window'


def test_a_torrent_the_client_gave_no_added_date_counts_all_of_it():
    up, _first, est = _windows(1000, 1500, (None, E(date(2026, 2, 27)), None))
    assert up[90] == {1: 1500} and 1 in est[90]


def test_a_torrent_re_added_since_the_first_point_counts_from_zero():
    up, _first, est = _windows(1000, 40, (E(date(2026, 2, 5)), E(date(2026, 2, 27)), None))
    assert up[90] == {1: 40} and not est[90]


def test_with_no_points_the_live_totals_are_the_first():
    now = E(TODAY) + 3600
    added = now - 100 * 86400
    up, first, est = prune.upload_windows([], {1: 1000}, TODAY, (30,),
                                          facts={1: (added, now - 60, now - 60)}, now=now)
    ws = E(TODAY - timedelta(days=30))
    assert first is None
    assert up[30] == {1: 1000 - int(1000 * (ws - added) / (now - added))} and 1 in est[30]


def test_an_estimate_is_never_zero_and_a_zero_never_an_estimate():
    """So "No upload" lists only titles the client's facts say earned nothing."""
    rng = random.Random(14)
    lo, hi = E(date(2024, 1, 1)), E(TODAY)
    for _ in range(3000):
        v = rng.choice((0, 0, rng.randrange(1, 10 ** 12)))
        live = max(0, v + rng.randrange(-10 ** 9, 10 ** 10)) if rng.random() < 0.9 else v
        added = rng.choice((None, rng.randrange(lo, hi)))
        lasts = sorted(rng.randrange(lo, hi) for _ in range(2))
        early = rng.choice((None, lasts[0]))
        up, _first, est = _windows(v, live, (added, lasts[1], early))
        for w, vals in up.items():
            assert 0 <= vals[1] <= live
            if 1 in est[w]:
                assert vals[1] > 0
            if vals[1] == 0:
                assert 1 not in est[w]


def test_the_publish_writes_and_thins_points_in_its_transaction(tmp_path):
    with real_db(tmp_path) as path:
        db.db_apply_upload_point({'write': {'2026-01-01': b'x', '2026-01-02': b'y'}, 'delete': []})
        db.db_apply_upload_point({'write': {'2026-01-03': b'z'}, 'delete': ['2026-01-01']})
        db.db_apply_upload_point(None)
        assert db.db_load_upload_points() == [('2026-01-02', b'y'), ('2026-01-03', b'z')]
        assert _points(path) == [('2026-01-02', b'y'), ('2026-01-03', b'z')]


# ═════════════════════════════════════════════════════════════════════════════
# Config
# ═════════════════════════════════════════════════════════════════════════════

def test_prune_is_on_only_with_a_plex_address_and_token():
    assert not prune.prune_enabled({})
    assert not prune.prune_enabled({'PLEX_URL': 'http://plex:32400'})
    assert not prune.prune_enabled({'PLEX_URL': '  ', 'PLEX_TOKEN': 't'})
    assert prune.prune_enabled({'PLEX_URL': 'http://plex:32400', 'PLEX_TOKEN': 't'})


@pytest.mark.parametrize('data, needle', [
    ({'PLEX_URL': 'plex:32400'}, 'Plex URL'),
    ({'TAUTULLI_URL': 'ftp://t'}, 'Tautulli URL'),
    ({'PRUNE_WATCH_USERS': 'all'}, 'PRUNE_WATCH_USERS'),
    ({'PRUNE_WATCH_USERS': ['1'] * 201}, 'PRUNE_WATCH_USERS'),
    ({'PRUNE_WATCH_USERS': [True]}, 'PRUNE_WATCH_USERS'),
    ({'PRUNE_TRACKER_RULES': []}, 'PRUNE_TRACKER_RULES'),
    ({'PRUNE_TRACKER_RULES': {'t': {'min_seed_days': -1}}}, 'min_seed_days'),
    ({'PRUNE_TRACKER_RULES': {'t': {'min_seed_days': 9999}}}, 'min_seed_days'),
    ({'PRUNE_KEEP_LABEL': 'x' * 101}, 'PRUNE_KEEP_LABEL'),
])
def test_validation_refuses_what_prune_cannot_read(data, needle):
    errors = db.validate_config(dict(db.DEFAULT_CONFIG, **data))
    errors = errors[0] if isinstance(errors, tuple) else errors
    assert any(needle in e for e in errors), errors


def test_validation_accepts_the_defaults_and_a_full_setup():
    full = dict(db.DEFAULT_CONFIG, PLEX_URL='http://plex:32400', PLEX_TOKEN='t',
                TAUTULLI_URL='https://tautulli.lan', PRUNE_WATCH_USERS=['1', 22],
                PRUNE_TRACKER_RULES={'t.example': {'min_seed_days': 14}})
    for cfg in (dict(db.DEFAULT_CONFIG), full):
        errors = db.validate_config(cfg)
        errors = errors[0] if isinstance(errors, tuple) else errors
        assert not [e for e in errors if 'PRUNE' in e or 'Plex' in e or 'Tautulli' in e], errors


class TestConfigRoute:
    @pytest.fixture(autouse=True)
    def _db(self, tmp_path):
        with real_db(tmp_path):
            yield

    def _post(self, data):
        with patch('app._is_local_client', return_value=True), patch('app.restart_watchdog'):
            return app.app.test_client().post('/api/config', json=data)

    def _get(self):
        with patch('app._is_local_client', return_value=True):
            return app.app.test_client().get('/api/config').get_json()

    def test_secrets_are_masked_and_a_masked_save_keeps_them(self):
        assert self._post({'PLEX_URL': 'http://plex:32400', 'PLEX_TOKEN': 'secret-token',
                           'TAUTULLI_API_KEY': 'k2'}).status_code == 200
        got = self._get()
        got = got.get('config', got)
        assert got['PLEX_TOKEN'] == '__stored__' and got['TAUTULLI_API_KEY'] == '__stored__'
        assert self._post({'PLEX_TOKEN': '__stored__', 'TAUTULLI_API_KEY': ''}).status_code == 200
        cfg = db.db_load_config()
        assert cfg['PLEX_TOKEN'] == 'secret-token' and cfg['TAUTULLI_API_KEY'] == 'k2'
        assert cfg['PLEX_URL'] == 'http://plex:32400', 'a save without the key keeps it'

    def test_the_viewers_and_rules_round_trip(self):
        # A rule is its seed-time minimum alone (P13): a stale page's `counts`
        # is dropped, and a tracker with no minimum isn't stored.
        assert self._post({'PRUNE_WATCH_USERS': ['1', 22],
                           'PRUNE_TRACKER_RULES': {'t.example': {'min_seed_days': 14, 'counts': False},
                                                   'z.example': {'min_seed_days': 0, 'counts': False}},
                           }).status_code == 200
        cfg = db.db_load_config()
        assert cfg['PRUNE_WATCH_USERS'] == ['1', '22']
        assert cfg['PRUNE_TRACKER_RULES'] == {'t.example': {'min_seed_days': 14}}
        assert self._post({'MEDIA_PATH': ''}).status_code == 200
        assert db.db_load_config()['PRUNE_WATCH_USERS'] == ['1', '22'],             'a save without the key keeps the stored list'

    def test_a_rule_that_is_not_a_number_is_refused(self):
        assert self._post({'PRUNE_TRACKER_RULES': {'t': {'min_seed_days': 'abc'}}}).status_code == 400


def test_the_debug_report_says_what_is_set_and_never_who_or_where():
    import debug
    cfg = dict(db.DEFAULT_CONFIG, PLEX_URL='http://plexbox.lan:32400', PLEX_TOKEN='sekrit',
               TAUTULLI_URL='http://tautulli.lan', TAUTULLI_API_KEY='k',
               PRUNE_WATCH_USERS=['8817', '9001'],
               PRUNE_TRACKER_RULES={'t.example': {'min_seed_days': 3}})
    out = debug._sanitized_config(cfg)
    text = repr(out)
    for leak in ('plexbox', 'sekrit', 'tautulli.lan', '8817', '9001', 't.example'):
        assert leak not in text
    assert out['plex_configured'] is True and out['prune_watch_users_picked'] == 2
    assert 'PLEX_URL' in debug._ADDRESS_KEYS and 'TAUTULLI_URL' in debug._ADDRESS_KEYS
