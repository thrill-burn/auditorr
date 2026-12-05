"""TRIAGE T28: the arrs' stuck queue items, read live and classified.

A download whose files are already the library's sits in Sonarr's queue for
good when Sonarr refuses the import. auditorr reads every arr's queue, finds
each stuck download's torrent in the client by its hash, and says whether its
videos are the library's files (the same inode), provably not, or unknown.

Library and torrent files are real files in `tmp_path`, hardlinked where the
library holds them, so every verdict rests on a real `stat`. The arrs are a
fake `arr._arr_get`; the client is a fake listing.
"""
import logging
import os
from contextlib import ExitStack
from unittest.mock import patch

import pytest

import app
import arr
import arr_queue
import sources

SONARR = {'id': 'tv', 'service': 'sonarr', 'name': 'TV', 'base_url': 'http://sonarr:8989', 'api_key': 'k',
          'remote_path': '', 'media_path': '', 'local_media_path': '', 'external_url': ''}
RADARR = {'id': 'mov', 'service': 'radarr', 'name': 'Movies', 'base_url': 'http://radarr:7878', 'api_key': 'k',
          'remote_path': '', 'media_path': '', 'local_media_path': '', 'external_url': ''}

H_PACK = 'a' * 40
H_OTHER = 'b' * 40
H_GONE = 'c' * 40
H_MOVIE = 'd' * 40


def _rec(qid, h, *, series=7, episode=None, season=1, state='importBlocked', status='warning',
         client='qBittorrent', protocol='torrent', title='Quiet.Harbour.S01.1080p.WEB-DL-GRP',
         msg='Episode file already imported', movie=None, dl_status='completed'):
    r = {'id': qid, 'title': title, 'status': dl_status, 'trackedDownloadState': state,
         'trackedDownloadStatus': status, 'downloadId': h.upper() if h else None, 'protocol': protocol,
         'downloadClient': client, 'size': 4_000_000_000, 'sizeleft': 0,
         'statusMessages': [{'title': title, 'messages': [msg] if msg else []}]}
    if movie is not None:
        r['movieId'] = movie
    else:
        r.update(seriesId=series, episodeId=episode, seasonNumber=season)
    return r


def _row(h, name, save_path, *, progress=1.0, instance_id=None, instance_name=None, category='tv-sonarr'):
    return {'reg': sources.registration_key(instance_id, h), 'hash': h, 'name': name, 'size': 1,
            'save_path': save_path, 'content_path': f'{save_path}/{name}', 'progress': progress,
            'completion_on': 1 if progress >= 1.0 else 0, 'tracker': 'tracker.example',
            'category': category, 'instance_id': instance_id, 'instance_name': instance_name}


@pytest.fixture
def disk(tmp_path):
    """A season pack of three episodes and an .nfo in the torrent folder, each
    episode hardlinked into the library, and a movie that isn't."""
    tor = tmp_path / 'torrents' / 'Quiet.Harbour.S01.1080p.WEB-DL-GRP'
    lib = tmp_path / 'media' / 'Quiet Harbour' / 'Season 01'
    tor.mkdir(parents=True)
    lib.mkdir(parents=True)
    pack, library = [], []
    for n in (1, 2, 3):
        t = tor / f'Quiet.Harbour.S01E{n:02d}.1080p.WEB-DL-GRP.mkv'
        t.write_bytes(b'x' * n)
        lf = lib / f'Quiet Harbour - S01E{n:02d}.mkv'
        os.link(t, lf)
        pack.append(str(t).replace('\\', '/'))
        library.append(str(lf).replace('\\', '/'))
    nfo = tor / 'Quiet.Harbour.S01.1080p.WEB-DL-GRP.nfo'
    nfo.write_bytes(b'n')
    pack.append(str(nfo).replace('\\', '/'))
    movie_dir = tmp_path / 'torrents' / 'Lantern.2020.1080p.BluRay-GRP'
    movie_dir.mkdir()
    movie = movie_dir / 'Lantern.2020.1080p.BluRay-GRP.mkv'
    movie.write_bytes(b'm')
    return {'tmp': tmp_path, 'pack': pack, 'library': library,
            'pack_dir': str(tor).replace('\\', '/'), 'movie': str(movie).replace('\\', '/'),
            'movie_dir': str(movie_dir).replace('\\', '/')}


class Arrs:
    """A fake `arr._arr_get` answering queue pages and file lists per instance."""

    def __init__(self, queues, files=None, fail=()):
        self.queues, self.files, self.fail, self.calls = queues, files or {}, set(fail), []

    def __call__(self, base_url, api_key, path, timeout=10):
        self.calls.append((base_url, path))
        conn = 'tv' if 'sonarr' in base_url else 'mov'
        if (conn, path.split('?')[0]) in self.fail:
            raise OSError('connection refused')
        if path.startswith('/api/v3/queue'):
            recs = self.queues.get(conn, [])
            return {'page': 1, 'pageSize': 200, 'totalRecords': len(recs), 'records': recs}
        if path.startswith('/api/v3/episodefile') or path.startswith('/api/v3/moviefile'):
            return self.files.get((conn, path), [])
        raise AssertionError(f'unexpected arr call {path}')


def _report(arrs, rows=None, report=None, listings=None, conns=(SONARR,), cfg=None, titles=(),
            list_raises=None, **kw):
    cfg = cfg or {}
    with ExitStack() as st:
        st.enter_context(patch.object(arr, '_arr_get', arrs))
        st.enter_context(patch.object(arr, 'normalize_arr_connections', side_effect=lambda c, **k: list(conns)))
        st.enter_context(patch.object(arr, 'fetch_arr_all_titles_result', return_value=(list(titles), [])))
        lt = st.enter_context(patch.object(
            sources, 'list_torrents_detailed',
            side_effect=list_raises or (lambda c: (rows or [], report or {'instances_failed': []}))))
        fp = st.enter_context(patch.object(sources, 'fetch_torrent_file_paths',
                                           side_effect=lambda c, items: {
                                               (i.get('reg') or i['hash']): (listings or {}).get(i['hash'])
                                               for i in items}))
        out = arr_queue.stuck_queue_report(cfg, **kw)
        out['_listed'] = lt.call_count
        out['_file_lists'] = fp.call_count
        return out


def _pack_queue(h=H_PACK, **kw):
    return [_rec(10 + n, h, episode=70 + n, **kw) for n in (1, 2, 3)]


def _episode_files(disk):
    return {('tv', '/api/v3/episodefile?seriesId=7'): [{'path': p, 'seriesId': 7} for p in disk['library']]}


def _by(out):
    return {i['download_id'].lower() or i['key']: i for i in out['items']}


# ═════════════════════════════════════════════════════════════════════════════
# Which records are stuck
# ═════════════════════════════════════════════════════════════════════════════

class TestStuck:

    @pytest.mark.parametrize('rec, stuck', [
        ({'trackedDownloadState': 'importBlocked', 'trackedDownloadStatus': 'warning'}, True),
        ({'trackedDownloadState': 'importPending', 'trackedDownloadStatus': 'ok'}, True),
        ({'trackedDownloadState': 'downloading', 'trackedDownloadStatus': 'warning'}, True),
        ({'trackedDownloadState': 'failedPending', 'trackedDownloadStatus': 'error'}, True),
        ({'trackedDownloadState': 'downloading', 'trackedDownloadStatus': 'ok'}, False),
        ({'trackedDownloadState': 'importing', 'trackedDownloadStatus': 'ok'}, False),
        # A pending release isn't in a client yet; its DELETE takes another path.
        ({'status': 'delay'}, False),
        ({'status': 'downloadClientUnavailable', 'trackedDownloadStatus': 'warning'}, False),
        ({'status': 'fallback'}, False),
    ])
    def test_which_records_are_stuck(self, rec, stuck):
        assert arr.queue_record_stuck(rec) is stuck

    def test_a_pack_listed_once_per_episode_is_one_download(self, disk):
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        out = _report(arrs, rows=[_row(H_PACK, 'Quiet.Harbour.S01.1080p.WEB-DL-GRP', disk['pack_dir'].rsplit('/', 1)[0])],
                      listings={H_PACK: disk['pack']})
        assert len(out['items']) == 1
        item = out['items'][0]
        assert (item['queue_ids'], item['episodes'], item['seasons']) == ([11, 12, 13], 3, [1])
        assert item['download_id'] == H_PACK.upper()
        assert item['messages'] == ['Episode file already imported']

    def test_nothing_stuck_asks_the_client_nothing(self):
        arrs = Arrs({'tv': [_rec(1, H_PACK, state='downloading', status='ok')]})
        out = _report(arrs)
        assert out['items'] == [] and out['_listed'] == 0
        assert out['client'] == {'checked': None}
        assert out['connections'] == [{'id': 'tv', 'name': 'TV', 'service': 'sonarr', 'ok': True, 'stuck': 0}]


# ═════════════════════════════════════════════════════════════════════════════
# The verdicts
# ═════════════════════════════════════════════════════════════════════════════

class TestVerdicts:

    def _pack_row(self, disk, **kw):
        return _row(H_PACK, 'Quiet.Harbour.S01.1080p.WEB-DL-GRP', disk['pack_dir'].rsplit('/', 1)[0], **kw)

    def test_every_video_the_librarys_file_is_in_library(self, disk):
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        out = _report(arrs, rows=[self._pack_row(disk)], listings={H_PACK: disk['pack']},
                      titles=[{'connection_id': 'tv', 'arr_id': 7, 'title': 'Quiet Harbour', 'year': 2025}])
        item = out['items'][0]
        # The .nfo isn't a video, so it doesn't count either way.
        assert (item['verdict'], item['videos'], item['linked']) == ('in_library', 3, 3)
        assert (item['arr_title'], item['year']) == ('Quiet Harbour', 2025)
        assert item['torrent']['category'] == 'tv-sonarr'
        assert item['torrent']['reg'] == H_PACK
        assert out['client'] == {'checked': True}

    def test_a_sample_is_not_a_video_that_has_to_be_in_the_library(self, disk):
        sample = os.path.join(disk['pack_dir'], 'Sample', 'quiet.harbour.s01e01.sample.mkv')
        os.makedirs(os.path.dirname(sample))
        open(sample, 'wb').write(b's')
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        out = _report(arrs, rows=[self._pack_row(disk)],
                      listings={H_PACK: disk['pack'] + [sample.replace('\\', '/')]})
        assert out['items'][0]['verdict'] == 'in_library'

    def test_one_video_not_linked_and_finished_is_not_in_library(self, disk):
        extra = os.path.join(disk['pack_dir'], 'Quiet.Harbour.S01E04.1080p.WEB-DL-GRP.mkv')
        open(extra, 'wb').write(b'4')
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        out = _report(arrs, rows=[self._pack_row(disk)],
                      listings={H_PACK: disk['pack'] + [extra.replace('\\', '/')]})
        item = out['items'][0]
        assert (item['verdict'], item['videos'], item['linked']) == ('not_in_library', 4, 3)

    def test_not_linked_and_unfinished_is_downloading(self, disk):
        arrs = Arrs({'tv': [_rec(1, H_MOVIE, series=8, state='downloading', status='warning',
                                 msg='The download is stalled with no connections')]})
        row = _row(H_MOVIE, 'Lantern.2020.1080p.BluRay-GRP', disk['movie_dir'].rsplit('/', 1)[0], progress=0.4)
        out = _report(arrs, rows=[row], listings={H_MOVIE: [disk['movie']]})
        assert out['items'][0]['verdict'] == 'downloading'

    def test_completion_unknown_is_unknown(self, disk):
        arrs = Arrs({'tv': [_rec(1, H_MOVIE, series=8)]})
        row = {**_row(H_MOVIE, 'Lantern', disk['movie_dir'].rsplit('/', 1)[0]), 'progress': None, 'completion_on': None}
        out = _report(arrs, rows=[row], listings={H_MOVIE: [disk['movie']]})
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'completion_unknown')

    def test_a_download_gone_from_a_client_auditorr_reads_is_not_in_client(self, disk):
        # Another download through the same arr download client is in the
        # listing, so that client is auditorr's.
        healthy = _rec(5, H_OTHER, series=9, state='downloading', status='ok')
        arrs = Arrs({'tv': [_rec(1, H_GONE), healthy]})
        out = _report(arrs, rows=[_row(H_OTHER, 'Other', '/x')])
        item = out['items'][0]
        assert (item['verdict'], item['torrent']) == ('not_in_client', None)
        assert out['_file_lists'] == 0

    def test_a_download_in_a_client_auditorr_cant_see_is_unknown(self, disk):
        # The only download through that arr client is this one: nothing shows
        # auditorr reads that client at all.
        arrs = Arrs({'tv': [_rec(1, H_GONE, client='Seedbox qBittorrent'),
                            _rec(5, H_OTHER, series=9, state='downloading', status='ok')]})
        out = _report(arrs, rows=[_row(H_OTHER, 'Other', '/x')])
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'other_client')

    def test_a_listing_short_an_instance_never_says_not_in_client(self, disk):
        arrs = Arrs({'tv': [_rec(1, H_GONE), _rec(5, H_OTHER, series=9, state='downloading', status='ok')]})
        out = _report(arrs, rows=[_row(H_OTHER, 'Other', '/x')],
                      report={'instances_failed': [{'name': 'seedbox'}]})
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'client_unavailable')
        assert out['client'] == {'checked': False}

    def test_a_client_that_didnt_answer_is_unknown_and_usenet_is_unknown(self, disk):
        arrs = Arrs({'tv': [_rec(1, H_PACK),
                            _rec(2, None, series=9, protocol='usenet', client='SABnzbd')]})
        arrs.queues['tv'][1]['downloadId'] = 'SABnzbd_nzo_abc'
        out = _report(arrs, list_raises=sources.SourceConnectionError('qui connection error'))
        got = {i['download_id']: (i['verdict'], i['reason']) for i in out['items']}
        assert got == {H_PACK.upper(): ('unknown', 'client_unavailable'),
                       'SABnzbd_nzo_abc': ('unknown', 'usenet')}
        assert out['client'] == {'checked': False}

    def test_a_hash_on_two_qui_instances_is_unknown_and_names_them(self, disk):
        arrs = Arrs({'tv': [_rec(1, H_PACK)]})
        rows = [_row(H_PACK, 'P', '/x', instance_id=1, instance_name='main'),
                _row(H_PACK, 'P', '/y', instance_id=2, instance_name='seedbox')]
        out = _report(arrs, rows=rows)
        item = out['items'][0]
        assert (item['verdict'], item['reason'], item['instances']) == ('unknown', 'ambiguous', ['main', 'seedbox'])
        assert out['_file_lists'] == 0

    def test_a_file_list_that_didnt_load_is_unknown(self, disk):
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        out = _report(arrs, rows=[self._pack_row(disk)], listings={H_PACK: None})
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'listing_unavailable')

    def test_an_unreadable_library_decides_only_what_nlink_proves(self, disk):
        # Sonarr didn't list the series' files. The linked episodes might be
        # the library's, so the download is unknown, never not_in_library.
        arrs = Arrs({'tv': _pack_queue()}, fail={('tv', '/api/v3/episodefile')})
        out = _report(arrs, rows=[self._pack_row(disk)], listings={H_PACK: disk['pack']})
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'arr_unavailable')
        # A video with no other link is no library file's, whatever the arr says.
        arrs = Arrs({'tv': [_rec(1, H_MOVIE, series=8)]}, fail={('tv', '/api/v3/episodefile')})
        row = _row(H_MOVIE, 'Lantern', disk['movie_dir'].rsplit('/', 1)[0])
        out = _report(arrs, rows=[row], listings={H_MOVIE: [disk['movie']]})
        assert out['items'][0]['verdict'] == 'not_in_library'

    def test_a_download_the_arr_couldnt_place_is_unknown_while_its_videos_have_links(self, disk):
        recs = [_rec(1, H_PACK, series=0)]
        arrs = Arrs({'tv': recs})
        out = _report(arrs, rows=[self._pack_row(disk)], listings={H_PACK: disk['pack']})
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'no_arr_item')
        assert not any('episodefile' in p for _, p in arrs.calls)

    def test_a_vanished_video_is_unknown(self, disk):
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        out = _report(arrs, rows=[self._pack_row(disk)],
                      listings={H_PACK: disk['pack'] + [disk['pack_dir'] + '/gone.S01E09.mkv']})
        assert (out['items'][0]['verdict'], out['items'][0]['reason']) == ('unknown', 'stat_failed')

    def test_client_paths_are_remapped_before_they_are_stated(self, disk):
        remote = '/remote/torrents'
        local = str(disk['tmp'] / 'torrents').replace('\\', '/')
        listing = [p.replace(local, remote) for p in disk['pack']]
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        row = _row(H_PACK, 'Quiet.Harbour.S01.1080p.WEB-DL-GRP', remote)
        out = _report(arrs, rows=[row], listings={H_PACK: listing},
                      cfg={'REMOTE_PATH': remote, 'LOCAL_PATH': local})
        assert out['items'][0]['verdict'] == 'in_library'

    def test_a_radarr_movie_is_read_by_its_own_file_list(self, disk):
        lib = disk['tmp'] / 'media' / 'Lantern (2020)'
        lib.mkdir(parents=True)
        os.link(disk['movie'], lib / 'Lantern (2020).mkv')
        files = {('mov', '/api/v3/moviefile?movieId=9'): [
            {'path': str(lib / 'Lantern (2020).mkv'), 'movieId': 9},
            # An arr that ignores the filter: another movie's file is dropped.
            {'path': disk['pack'][0], 'movieId': 4}]}
        arrs = Arrs({'mov': [_rec(1, H_MOVIE, movie=9, title='Lantern.2020.1080p.BluRay-GRP')]}, files)
        row = _row(H_MOVIE, 'Lantern.2020.1080p.BluRay-GRP', disk['movie_dir'].rsplit('/', 1)[0], category='radarr')
        out = _report(arrs, rows=[row], listings={H_MOVIE: [disk['movie']]}, conns=(RADARR,))
        item = out['items'][0]
        assert (item['service'], item['arr_id'], item['verdict']) == ('radarr', 9, 'in_library')

    def test_past_the_limit_downloads_are_listed_unchecked(self, disk):
        recs = [_rec(n, f'{n:040x}', series=100 + n) for n in range(1, 5)]
        rows = [_row(f'{n:040x}', f'T{n}', '/x') for n in range(1, 5)]
        out = _report(Arrs({'tv': recs}), rows=rows, listings={}, limit=2)
        assert out['not_checked'] == 2
        reasons = sorted(i['reason'] for i in out['items'])
        assert reasons == ['listing_unavailable', 'listing_unavailable', 'not_checked', 'not_checked']

    def test_an_arr_that_didnt_answer_is_named_and_the_other_is_listed(self, disk):
        arrs = Arrs({'mov': [_rec(1, H_MOVIE, movie=9)]}, fail={('tv', '/api/v3/queue')})
        out = _report(arrs, rows=[], conns=(SONARR, RADARR))
        tv, mov = out['connections']
        assert (tv['ok'], 'connection refused' in tv['message']) == (False, True)
        assert (mov['ok'], mov['stuck']) == (True, 1)
        assert [i['connection_id'] for i in out['items']] == ['mov']

    def test_verdicts_sort_actionable_first(self, disk):
        healthy = _rec(5, H_OTHER, series=9, state='downloading', status='ok')
        arrs = Arrs({'tv': [_rec(1, None, series=8, protocol='usenet'), _rec(2, H_GONE, series=6),
                            *_pack_queue(), healthy]}, _episode_files(disk))
        arrs.queues['tv'][0]['downloadId'] = 'SABnzbd_nzo_x'
        out = _report(arrs, rows=[self._pack_row(disk), _row(H_OTHER, 'Other', '/x')],
                      listings={H_PACK: disk['pack']})
        assert [i['verdict'] for i in out['items']] == ['in_library', 'not_in_client', 'unknown']

    def test_no_hash_reaches_a_log_line(self, disk, caplog):
        arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
        with caplog.at_level(logging.DEBUG):
            _report(arrs, rows=[self._pack_row(disk)], listings={H_PACK: disk['pack']})
        text = ' '.join(r.getMessage() for r in caplog.records).lower()
        assert 'arr queue: 1 stuck download' in text
        assert H_PACK not in text


# ═════════════════════════════════════════════════════════════════════════════
# The endpoint
# ═════════════════════════════════════════════════════════════════════════════

def test_the_endpoint_answers_with_the_report_and_the_client_name(disk):
    arrs = Arrs({'tv': _pack_queue()}, _episode_files(disk))
    with ExitStack() as st:
        st.enter_context(patch.object(app, 'db_load_config', return_value={'TORRENT_SOURCE': 'qui'}))
        st.enter_context(patch.object(arr, '_arr_get', arrs))
        st.enter_context(patch.object(arr, 'normalize_arr_connections', side_effect=lambda c, **k: [SONARR]))
        st.enter_context(patch.object(arr, 'fetch_arr_all_titles_result', return_value=([], [])))
        st.enter_context(patch.object(sources, 'list_torrents_detailed', return_value=(
            [_row(H_PACK, 'Quiet.Harbour.S01.1080p.WEB-DL-GRP', disk['pack_dir'].rsplit('/', 1)[0])],
            {'instances_failed': []})))
        st.enter_context(patch.object(sources, 'fetch_torrent_file_paths',
                                      side_effect=lambda c, items: {H_PACK: disk['pack']}))
        resp = app.app.test_client().get('/api/workflows/triage/queue')
    body = resp.get_json()
    assert resp.status_code == 200
    assert (body['status'], body['client_name']) == ('success', 'qui')
    assert body['items'][0]['verdict'] == 'in_library'
    assert '_row' not in body['items'][0]['torrent']


def test_a_duplicate_arr_id_in_the_config_is_said_not_raised():
    with patch.object(arr, 'normalize_arr_connections', side_effect=ValueError('Duplicate id tv')):
        out = arr_queue.stuck_queue_report({})
    assert out['items'] == [] and out['config_error'] == 'Duplicate id tv'
