"""Sonarr's and Radarr's stuck queue items, read live and classified (TRIAGE T28).

A download whose files are already in the library can sit in an arr's queue for
good: the arr refuses the import (the episodes already hold that exact file)
and never clears the item. auditorr is the one tool that can prove a download's
files *are* the library's, so Triage reads every arr's queue when it opens and
says, per stuck download, which it is:

  in_library      the torrent is in the client, and every video it holds is the
                  same inode as a file the arr holds for that series or movie
  not_in_client   no torrent in the client has the download's hash, and the
                  client answered in full
  not_in_library  the torrent is in the client, complete, and at least one of
                  its videos is provably not a library file: a real import
                  problem, which is (or will be) a Triage row
  downloading     not every video is a library file, and the torrent isn't
                  finished: the arr's warning is about the download itself
  unknown         anything auditorr couldn't establish (R1): the client or the
                  arr didn't answer, a file list or a `stat` failed, the hash is
                  registered on two qui instances (S05), a Usenet download (no
                  infohash), or an arr download client auditorr doesn't read

**The join is live, never the last scan's.** A queue changes by the minute,
and the arr's `downloadId` is the torrent's infohash (upper-cased for
qBittorrent), so: one queue read per arr instance, one client listing, the file
lists of only the stuck torrents, one file list per title the arr is asked
about, and a `stat` of each side.

**A video is provably not a library file** when its inode isn't among the
title's library files and either every library file was stat'ed or the video
has no other hardlink (`st_nlink == 1`): no other directory entry, so no
library file. Anything short of that is `unknown`, never `not_in_library`.

**"Not in the client" needs evidence that the client is the arr's.** An arr can
download through a qBittorrent auditorr doesn't read, and every download there
is missing from auditorr's listing. So it holds only when another download in
the same arr's queue, through the same download client (the record's
`downloadClient`), *is* in auditorr's listing. Otherwise it's `unknown`
(`other_client`).

Counts and instance ids go in log lines, never a hash or a path.
"""
import logging
import os
import re

import arr
import sources
from audit import _is_sample_path

log = logging.getLogger(__name__)

# The most stuck downloads whose files are listed and stat'ed in one request.
# The rest are listed with the arr's own words and `unknown` (`not_checked`).
QUEUE_CHECK_MAX = 50

_HASH_RE = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')

VERDICT_ORDER = ('in_library', 'not_in_client', 'not_in_library', 'downloading', 'unknown')


def _video(path):
    p = str(path or '').replace('\\', '/')
    return os.path.splitext(p)[1].lower() in arr.VIDEO_EXTENSIONS and not _is_sample_path(p)


def _downloads(conn, records):
    """The stuck downloads in one arr's queue, one per `downloadId`.

    Sonarr lists a season pack once per episode, each record carrying the same
    download, so records are grouped by `downloadId` (compared lower-cased). A
    record with no id is a download of its own.
    """
    out = {}
    for r in records:
        if not isinstance(r, dict) or not arr.queue_record_stuck(r):
            continue
        did = str(r.get('downloadId') or '')
        key = did.lower() or f"queue:{r.get('id')}"
        d = out.get(key)
        if d is None:
            arr_id = r.get('movieId') if conn['service'] == 'radarr' else r.get('seriesId')
            d = out[key] = {
                'key':             f"{conn['id']}|{key}",
                'connection_id':   conn['id'],
                'connection_name': conn['name'],
                'service':         conn['service'],
                'download_id':     did,
                'queue_ids':       [],
                'arr_id':          arr_id if isinstance(arr_id, int) and not isinstance(arr_id, bool) and arr_id > 0 else None,
                'title':           str(r.get('title') or ''),
                'state':           str(r.get('trackedDownloadState') or ''),
                'status':          str(r.get('trackedDownloadStatus') or ''),
                'protocol':        str(r.get('protocol') or '').lower(),
                'download_client': str(r.get('downloadClient') or ''),
                'size':            r.get('size') if isinstance(r.get('size'), (int, float)) else None,
                'seasons':         [],
                'episodes':        0,
                '_records':        [],
            }
        d['_records'].append(r)
        if r.get('id') is not None:
            d['queue_ids'].append(r['id'])
        if r.get('episodeId') is not None:
            d['episodes'] += 1
        s = r.get('seasonNumber')
        if isinstance(s, int) and not isinstance(s, bool) and s not in d['seasons']:
            d['seasons'].append(s)
    for d in out.values():
        d['messages'] = arr._queue_messages(d.pop('_records'))
        d['seasons'].sort()
    return list(out.values())


def _stat_key(path):
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    if not st.st_ino:
        return None
    return (st.st_dev, st.st_ino), st.st_nlink


def _settle(item, *, row, listing, library, cfg):
    """Set `verdict`, `reason`, `videos` and `linked` for a download whose torrent is in the client.

    `listing` is the torrent's client-side file paths (`None`: couldn't ask),
    `library` the title's local library paths (`None`: couldn't ask, or the
    arr couldn't say which title the download is, `item['arr_id']` None).
    """
    if listing is None:
        item.update(verdict='unknown', reason='listing_unavailable')
        return
    remote, local = cfg.get('REMOTE_PATH', ''), cfg.get('LOCAL_PATH', '')
    videos = [p for p in listing if _video(p)]
    item['videos'] = len(videos)
    lib_keys, lib_failed = set(), library is None
    for p in library or ():
        got = _stat_key(p)
        if got is None:
            lib_failed = True
        else:
            lib_keys.add(got[0])
    linked = stat_failed = undecided = 0
    for p in videos:
        got = _stat_key(sources.remap_path(p, remote, local))
        if got is None:
            stat_failed += 1
        elif got[0] in lib_keys:
            linked += 1
        elif lib_failed and got[1] > 1:
            # Another link exists, and a library file auditorr couldn't read
            # may be it.
            undecided += 1
    item['linked'] = linked
    if videos and linked == len(videos):
        item.update(verdict='in_library', reason=None)
        return
    if stat_failed:
        item.update(verdict='unknown', reason='stat_failed')
        return
    if undecided:
        item.update(verdict='unknown', reason=('no_arr_item' if item['arr_id'] is None
                                               else 'arr_unavailable' if library is None else 'stat_failed'))
        return
    complete = sources.torrent_complete(row.get('progress'), row.get('completion_on'))
    if complete is True:
        item.update(verdict='not_in_library', reason=None)
    elif complete is False:
        item.update(verdict='downloading', reason=None)
    else:
        item.update(verdict='unknown', reason='completion_unknown')


def _titles(cfg):
    """`{(connection_id, arr_id): (title, year)}` from the cached title list, or {}.

    Display only: a name the list can't give is the release title instead,
    never a verdict.
    """
    try:
        rows, _ = arr.fetch_arr_all_titles_result(cfg)
    except Exception as e:
        log.debug("Arr queue: title list unavailable: %s", type(e).__name__)
        return {}
    return {(r.get('connection_id'), r.get('arr_id')): (r.get('title') or '', r.get('year'))
            for r in rows if isinstance(r, dict)}


def stuck_queue_report(cfg, limit=QUEUE_CHECK_MAX):
    """Every arr's stuck downloads, classified. Never raises for an arr or the client.

    `{'items', 'connections', 'client', 'not_checked'}`. `connections` names each
    arr instance with `ok` and, for one that didn't answer, `message`;
    `client.checked` is True (listed in full), False (no answer, or an
    instance short) or None (not asked: nothing stuck needed it).
    """
    try:
        conns = arr.normalize_arr_connections(cfg)
    except ValueError as e:
        return {'items': [], 'connections': [], 'client': {'checked': None},
                'not_checked': 0, 'config_error': str(e)}

    items, connections, queues = [], [], {}
    for conn in conns:
        entry = {'id': conn['id'], 'name': conn['name'], 'service': conn['service'], 'ok': True}
        try:
            records = arr.read_arr_queue(conn)
        except Exception as e:
            log.warning("Arr queue: could not read the %s queue on %s: %s", conn['service'], conn['id'], e)
            entry.update(ok=False, message=str(e) or type(e).__name__)
            connections.append(entry)
            continue
        queues[conn['id']] = records
        found = _downloads(conn, records)
        entry['stuck'] = len(found)
        connections.append(entry)
        items.extend(found)

    client = {'checked': None}
    if not items:
        return {'items': [], 'connections': connections, 'client': client, 'not_checked': 0}

    for it in items:
        it.update(verdict=None, reason=None, torrent=None, videos=None, linked=None)
        if it['protocol'] == 'usenet':
            it.update(verdict='unknown', reason='usenet')
        elif not _HASH_RE.match(it['download_id'].lower()):
            it.update(verdict='unknown', reason='no_download_id')

    torrent_items = [it for it in items if it['verdict'] is None]
    by_hash = {}
    if torrent_items:
        try:
            rows, report = sources.list_torrents_detailed(cfg)
        except Exception as e:
            log.warning("Arr queue: torrent listing failed: %s", e)
            rows, report = None, None
        failed = bool(report and report.get('instances_failed'))
        client['checked'] = rows is not None and not failed
        for r in rows or ():
            by_hash.setdefault(str(r.get('hash') or '').lower(), []).append(r)
        # Which arr download clients are provably auditorr's: a download through
        # them, anywhere in that arr's queue, is in the listing.
        seen_clients = {
            (cid, str(r.get('downloadClient') or ''))
            for cid, records in queues.items() for r in records
            if isinstance(r, dict) and str(r.get('downloadId') or '').lower() in by_hash
        }
        for it in torrent_items:
            found = by_hash.get(it['download_id'].lower()) or []
            if rows is None:
                it.update(verdict='unknown', reason='client_unavailable')
            elif len(found) > 1:
                it.update(verdict='unknown', reason='ambiguous',
                          instances=[str(r.get('instance_name') or r.get('instance_id') or '?') for r in found])
            elif not found:
                if failed:
                    it.update(verdict='unknown', reason='client_unavailable')
                elif not it['download_client'] or (it['connection_id'], it['download_client']) not in seen_clients:
                    it.update(verdict='unknown', reason='other_client')
                else:
                    it.update(verdict='not_in_client')
            else:
                r = found[0]
                it['torrent'] = {
                    'reg':           r.get('reg') or sources.registration_key(r.get('instance_id'), r.get('hash')),
                    'hash':          r.get('hash'),
                    'instance_id':   r.get('instance_id'),
                    'instance_name': r.get('instance_name'),
                    'name':          r.get('name') or '',
                    'tracker':       r.get('tracker') or '',
                    'category':      r.get('category') or '',
                    'complete':      sources.torrent_complete(r.get('progress'), r.get('completion_on')),
                    '_row':          r,
                }

    in_client = [it for it in items if it['verdict'] is None]
    checked, skipped = in_client[:limit], in_client[limit:]
    for it in skipped:
        it.update(verdict='unknown', reason='not_checked')
    if checked:
        listings = sources.fetch_torrent_file_paths(cfg, [it['torrent']['_row'] for it in checked])
        by_conn = {c['id']: c for c in conns}
        library = {}
        for it in checked:
            want = (it['connection_id'], it['arr_id'])
            if it['arr_id'] is None or want in library:
                continue
            try:
                library[want] = arr.arr_item_file_paths(cfg, by_conn[it['connection_id']], it['arr_id'])
            except Exception as e:
                log.warning("Arr queue: could not list a %s title's files on %s: %s",
                            it['service'], it['connection_id'], e)
                library[want] = None
        for it in checked:
            _settle(it, row=it['torrent']['_row'], listing=listings.get(it['torrent']['reg']),
                    library=library.get((it['connection_id'], it['arr_id'])), cfg=cfg)
    for it in items:
        if it['torrent'] is not None:
            it['torrent'].pop('_row', None)

    names = _titles(cfg)
    for it in items:
        it['arr_title'], it['year'] = names.get((it['connection_id'], it['arr_id'])) or ('', None)

    rank = {v: n for n, v in enumerate(VERDICT_ORDER)}
    items.sort(key=lambda i: (rank.get(i['verdict'], len(rank)), (i['arr_title'] or i['title']).lower()))
    counts = {v: sum(1 for i in items if i['verdict'] == v) for v in VERDICT_ORDER}
    log.info("Arr queue: %d stuck download(s) on %d instance(s): %s", len(items),
             sum(1 for c in connections if c['ok']),
             ', '.join(f'{n} {v}' for v, n in counts.items() if n))
    return {'items': items, 'connections': connections, 'client': client, 'not_checked': len(skipped)}
