"""Sonarr and Radarr, for Prune's delete (PRUNE P19): one unit read live, then changed.

A unit is a Radarr movie or one Sonarr season. Prune reads what the arr holds
for it, unmonitors it, deletes its library files, and reads back what happened.
Every call that changes something for Prune is in this file, and nothing here
decides whether a title may go: `app`'s plan and execute do that, and this is
called only after `ALLOW_LIBRARY_DELETE` and the checks.

What the arrs do, read off their source (`develop`, 2026-12-15 and -16):

* **A delete goes through the recycling bin when one is set**
  (`MediaFileDeletionService` → `RecycleBinProvider.DeleteFile`): the file is
  moved there, so its bytes come back only when the bin is emptied
  (`recycleBinCleanupDays`, 0 = never by itself). With no bin it's deleted.
* **The bulk delete takes one series or movie a call**: it looks the files'
  owner up once, from the first, and an empty list is an error.
* Both answer **409 when the root folder is missing or empty**, their own guard
  against an unmounted disk, and keep the file's row when its delete fails.
* **A season is unmonitored the way Sonarr's page does it**: the series is put
  back with that season's flag changed, and `SeriesService.UpdateSeries` sets
  every episode of it. Unmonitoring the episodes alone leaves the season's flag
  on, and an episode added later takes the flag (`RefreshEpisodeService`), so
  the rest of an airing season would still be grabbed.
* `SeasonSearch` skips unmonitored episodes and an unmonitored series;
  `MoviesSearch` from the API searches whatever it's given.

Nothing here logs a title or a path: the arrs put both in their messages, so a
failure logs its status, and the message goes to the page.
"""

import json
import logging
import urllib.error
import urllib.request

import arr

log = logging.getLogger(__name__)

# Deleting a season is one request that returns when the files are gone.
DELETE_TIMEOUT = 280


class ArrError(Exception):
    """The arr couldn't be asked, or refused. The message is for the page."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def connection(cfg, service, connection_id):
    for conn in arr.normalize_arr_connections(cfg, service=service):
        if conn['id'] == connection_id:
            return conn
    raise ArrError('That Sonarr or Radarr is no longer set up.', 'no_connection')


def _send(base_url, api_key, method, path, body=None, timeout=60):
    """One request to an arr's API address, with its answer parsed.

    Takes the address as a string, as `arr._arr_get` does, so a connection's
    browser-facing address can never be the one asked (#21)."""
    req = urllib.request.Request(
        base_url.rstrip('/') + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={'X-Api-Key': api_key, 'Content-Type': 'application/json'},
        method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _http_message(e):
    """What the arr said, from an HTTPError's body: both answer `{message}`."""
    try:
        body = json.loads(e.read() or b'{}')
        if isinstance(body, dict) and body.get('message'):
            return str(body['message'])
    except Exception:
        pass
    return f'HTTP {e.code}'


def _call(conn, method, path, body=None, timeout=60):
    name = conn['name']
    try:
        if method == 'GET':
            return arr._arr_get(conn['base_url'], conn['api_key'], path, timeout=timeout)
        return _send(conn['base_url'], conn['api_key'], method, path, body, timeout)
    except urllib.error.HTTPError as e:
        log.warning("Prune: %s answered %s to a %s", conn['service'], e.code, method)
        if e.code == 404:
            raise ArrError(f'{name} no longer has it.', 'gone') from e
        raise ArrError(f'{name}: {_http_message(e)}', 'refused') from e
    except Exception as e:
        log.warning("Prune: %s could not be reached (%s)", conn['service'], type(e).__name__)
        raise ArrError(f"{name} didn't answer ({type(e).__name__}).", 'unreachable') from e


def _rows(answer, conn, what):
    if not isinstance(answer, list):
        raise ArrError(f"{conn['name']} answered its {what} in a shape auditorr doesn't know.",
                       'unreachable')
    return [r for r in answer if isinstance(r, dict)]


def _series_episodes(conn, arr_id, season):
    got = _rows(_call(conn, 'GET', f'/api/v3/episode?seriesId={arr_id}&seasonNumber={season}',
                      timeout=arr._ARR_LIST_TIMEOUT), conn, 'episode list')
    # Filtered again: an arr that predates the parameter answers the whole series.
    return [{'id': e['id'], 'monitored': bool(e.get('monitored')),
             'file_id': e.get('episodeFileId') or 0}
            for e in got if e.get('id') is not None and e.get('seasonNumber') == season]


def read_unit(cfg, conn, arr_id, season, cache=None):
    """What the arr holds for a unit now. Raises `ArrError` when it can't say.

    `{title, monitored, season_monitored, files: [{id, path, size}], episodes:
    [{id, monitored, file_id}]}`: `monitored` is the movie's or the series' own
    flag, `season_monitored` the season's (None for a movie), each file's `path`
    as auditorr sees it (mapped as the media index maps it), and `episodes`
    every episode of the season, aired or not. `cache` keeps a series' own two
    answers for a plan holding several of its seasons.
    """
    arr_id = int(arr_id)
    cache = {} if cache is None else cache
    radarr = conn['service'] == 'radarr'
    key = (conn['id'], arr_id)
    got = cache.get(key)
    if got is None:
        if radarr:
            item = _call(conn, 'GET', f'/api/v3/movie/{arr_id}', timeout=30)
            files = _call(conn, 'GET', f'/api/v3/moviefile?movieId={arr_id}',
                          timeout=arr._ARR_LIST_TIMEOUT)
        else:
            item = _call(conn, 'GET', f'/api/v3/series/{arr_id}', timeout=30)
            files = _call(conn, 'GET', f'/api/v3/episodefile?seriesId={arr_id}',
                          timeout=arr._ARR_LIST_TIMEOUT)
        if not isinstance(item, dict):
            raise ArrError(f"{conn['name']} answered in a shape auditorr doesn't know.", 'unreachable')
        got = cache[key] = (item, _rows(files, conn, 'file list'))
    item, rows = got
    owner = 'movieId' if radarr else 'seriesId'
    mine = [f for f in rows if f.get('id') is not None and f.get('path')
            and f.get(owner, arr_id) == arr_id
            and (radarr or f.get('seasonNumber') == season)]
    mapped = arr._apply_arr_media_path_mapping([{'path': f['path']} for f in mine], conn, cfg)
    flag = None
    if not radarr:
        flag = next((bool(s.get('monitored')) for s in item.get('seasons') or []
                     if isinstance(s, dict) and s.get('seasonNumber') == season), None)
    return {
        'title': str(item.get('title') or ''),
        'monitored': bool(item.get('monitored')),
        'season_monitored': flag,
        'files': [{'id': f['id'], 'path': m['path'], 'size': f.get('size')}
                  for f, m in zip(mine, mapped)],
        'episodes': [] if radarr else _series_episodes(conn, arr_id, season),
    }


def recycle_bin(conn):
    """`{'on': bool, 'days': n}` for a connection, or None when it didn't say."""
    try:
        got = _call(conn, 'GET', '/api/v3/config/mediamanagement', timeout=30)
    except ArrError:
        return None
    if not isinstance(got, dict) or 'recycleBin' not in got:
        return None
    try:
        days = int(got.get('recycleBinCleanupDays') or 0)
    except (TypeError, ValueError):
        days = 0
    return {'on': bool(str(got.get('recycleBin') or '').strip()), 'days': days}


def _set_season(conn, arr_id, season, monitored):
    """Set one season's flag, and with it every episode of the season: the series
    as it stands, put back with that flag changed (Sonarr's own page does this)."""
    series = _call(conn, 'GET', f'/api/v3/series/{arr_id}', timeout=30)
    if not isinstance(series, dict) or series.get('id') != arr_id:
        raise ArrError(f"{conn['name']} answered in a shape auditorr doesn't know.", 'unreachable')
    hit = False
    for s in series.get('seasons') or []:
        if isinstance(s, dict) and s.get('seasonNumber') == season:
            if bool(s.get('monitored')) == monitored:
                return
            s['monitored'] = monitored
            hit = True
    if hit:
        _call(conn, 'PUT', f'/api/v3/series/{arr_id}', series, timeout=60)


def _set_episodes(conn, ids, monitored):
    if ids:
        _call(conn, 'PUT', '/api/v3/episode/monitor',
              {'episodeIds': sorted(ids), 'monitored': monitored}, timeout=60)


def _set_movie(conn, arr_id, monitored):
    _call(conn, 'PUT', '/api/v3/movie/editor',
          {'movieIds': [arr_id], 'monitored': monitored}, timeout=60)


def unmonitor(conn, arr_id, season):
    """Unmonitor a movie, or a season and every episode of it, and read it back.

    Raises `ArrError` when the arr still monitors any of it: deleting a file the
    arr still wants has it grabbed again."""
    arr_id = int(arr_id)
    if conn['service'] == 'radarr':
        _set_movie(conn, arr_id, False)
        item = _call(conn, 'GET', f'/api/v3/movie/{arr_id}', timeout=30)
        left = bool((item or {}).get('monitored'))
    else:
        _set_season(conn, arr_id, season, False)
        still = [e['id'] for e in _series_episodes(conn, arr_id, season) if e['monitored']]
        _set_episodes(conn, still, False)
        left = any(e['monitored'] for e in _series_episodes(conn, arr_id, season)) if still else False
    if left:
        raise ArrError(f"{conn['name']} still monitors it.", 'still_monitored')


def monitor(conn, arr_id, season, before, with_files=True):
    """Monitor a unit as `before` had it (`read_unit`'s shape, or a pruned
    record's), and, `with_files`, every episode that held a file too.

    Undoing a delete that removed nothing passes `with_files=False`: exactly
    what was monitored. A re-grab wants the episodes it's bringing back, which
    weren't all monitored if the files came some other way. Returns the episode
    ids monitored (empty for a movie)."""
    arr_id = int(arr_id)
    if conn['service'] == 'radarr':
        if before.get('monitored') or with_files:
            _set_movie(conn, arr_id, True)
        return []
    want = {e['id'] for e in before.get('episodes') or []
            if e.get('monitored') or (with_files and e.get('file_id'))}
    if before.get('season_monitored'):
        # The flag sets every episode, so the ones that weren't wanted go back.
        _set_season(conn, arr_id, season, True)
    now = _series_episodes(conn, arr_id, season)
    _set_episodes(conn, [e['id'] for e in now if e['id'] in want and not e['monitored']], True)
    known = {e['id'] for e in before.get('episodes') or []}
    _set_episodes(conn, [e['id'] for e in now
                         if e['id'] in known and e['id'] not in want and e['monitored']], False)
    return sorted(e['id'] for e in now if e['id'] in want)


def delete_files(conn, file_ids):
    """Delete library files through the arr. One series' or one movie's only.

    Raises `ArrError` when the arr refused or didn't answer, which doesn't say
    nothing went: the caller reads the unit back either way."""
    ids = sorted({int(i) for i in file_ids})
    if not ids:
        return
    if conn['service'] == 'radarr':
        _call(conn, 'DELETE', '/api/v3/moviefile/bulk', {'movieFileIds': ids}, timeout=DELETE_TIMEOUT)
    else:
        _call(conn, 'DELETE', '/api/v3/episodefile/bulk', {'episodeFileIds': ids}, timeout=DELETE_TIMEOUT)


def search(conn, arr_id, season):
    """Ask the arr to find the unit again: its own automatic search."""
    body = ({'name': 'MoviesSearch', 'movieIds': [int(arr_id)]} if conn['service'] == 'radarr'
            else {'name': 'SeasonSearch', 'seriesId': int(arr_id), 'seasonNumber': season})
    _call(conn, 'POST', '/api/v3/command', body, timeout=30)
