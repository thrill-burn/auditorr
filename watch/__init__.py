"""Who watched what, for Prune (PRUNE §2 decision 1, P1, P6, P12).

A dispatcher like `sources/`: the page asks here, and a backend answers. Plex
says what's in the library (each movie's files, each show's folders, labels).
The plays are Plex's own history (completed views only), and with Tautulli
configured Tautulli's too, merged (P15): Tautulli says how far each play got,
and Plex has the views Tautulli missed (while it was down, before it was
installed, under a show key Plex has since replaced). Jellyfin or Emby would be
another pair of backends.

**A play** is `{kind, key, show, season, episode, at, pct, user, src}`: `kind`
`'movie'` or `'episode'`, `key` the item's rating key, `show` an episode's
show's rating key, `season`/`episode` its indexes, `at` epoch seconds, `pct`
0–100, `user` its source's account id, `src` `'tautulli'` or `'plex'`. A
Tautulli play also has `until`, when it last stopped (or None).

**Viewers** (`PRUNE_WATCH_USERS`) are account ids prefixed by their source,
`t:` Tautulli's (plex.tv's ids) and `p:` Plex's own (the server's, the owner
is 1): the two number one person differently. The accounts listed are
Tautulli's when it's configured, else Plex's. A pick from the other source is
ignored and said so, never read as nobody. None means everyone. Account names
and ids are personal: never logged, never in the debug report.
"""

import logging
import os

from . import _plex, _tautulli
from ._plex import PlexError
from ._tautulli import TautulliError

log = logging.getLogger(__name__)

WatchError = (PlexError, TautulliError)


def configured(cfg):
    return bool(str(cfg.get('PLEX_URL') or '').strip() and str(cfg.get('PLEX_TOKEN') or '').strip())


def history_source(cfg):
    """`'tautulli'` when Tautulli is configured, else `'plex'`."""
    if str(cfg.get('TAUTULLI_URL') or '').strip() and str(cfg.get('TAUTULLI_API_KEY') or '').strip():
        return 'tautulli'
    return 'plex'


_PREFIX = {'tautulli': 't:', 'plex': 'p:'}


def accounts(cfg):
    """`(source, [{id, name}])`, ids prefixed (see the module docstring)."""
    src = history_source(cfg)
    rows = _tautulli.user_names(cfg) if src == 'tautulli' else _plex.accounts(cfg)
    p = _PREFIX[src]
    return src, [{'id': p + a['id'], 'name': a['name']} for a in rows]


def viewer_filter(cfg):
    """`(allowed ids or None, picks ignored)` for the history source in use.

    `allowed` is the set of the source's own ids (unprefixed) to count, or None
    for everyone. `ignored` is how many stored picks belong to another source:
    with every pick ignored, everyone counts and the page says why. **An empty
    pick counts everyone, never no one**: counting no one reads every title
    as never watched, which makes the whole library a candidate.
    """
    picks = cfg.get('PRUNE_WATCH_USERS')
    if not isinstance(picks, list):
        return None, 0
    p = _PREFIX[history_source(cfg)]
    mine = {str(x)[len(p):] for x in picks if str(x).startswith(p)}
    ignored = sum(1 for x in picks if not str(x).startswith(p))
    if not mine:
        return None, ignored
    return mine, ignored


# How far outside a Tautulli play's start and stop Plex's record of the same
# viewing can fall. Plex records a view when playback passes its watched mark,
# which is inside the session; the hour is slack, not a guess at the gap.
MATCH_SLACK = 3600
# A Tautulli play with no stop time is taken to have run this long.
NO_STOP_SPAN = 6 * 3600


def _item(p):
    """What a play is of, as both sources spell it: a movie by its key, an
    episode by its show's key and its season and episode (an episode's own key
    changes when its file is replaced; its place in the show doesn't)."""
    if p['kind'] == 'movie':
        return ('m', p['key']) if p['key'] else None
    if p['show'] and p['season'] is not None and p['episode'] is not None:
        return ('e', p['show'], p['season'], p['episode'])
    return ('k', p['key']) if p['key'] else None


def merge_plays(taut, plex):
    """Tautulli's plays and Plex's views as one history (P15).

    Returns `(rows, added, viewer_of)`. `rows` is every Tautulli play, and
    `added` the Plex views Tautulli has no play for. A Plex view of the same
    item inside a Tautulli play's start and stop (`MATCH_SLACK` either side) is
    that play: it's dropped, one view to one play, and the play reads finished,
    since Plex only records a view once it counts it watched (Tautulli's
    percentage can stop short of the page's 85%, at credits). Anything else
    Plex has is added: a view while Tautulli was down, before it was installed,
    or of a show Plex has since given a new key, whose Tautulli plays then name
    one it no longer lists.

    `viewer_of` maps a Plex account id to a Tautulli one, learned from the views
    both recorded, since the two number one person differently: by a majority
    of the matches where only one Tautulli play could be the view, so two
    people watching together teach nothing.
    """
    by_item = {}
    for i, t in enumerate(taut):
        k = _item(t)
        if k is not None:
            by_item.setdefault(k, []).append(i)
    used = set()
    votes = {}
    added = []
    for p in plex:
        k = _item(p)
        cands = []
        for i in by_item.get(k, ()) if k is not None else ():
            t = taut[i]
            end = t.get('until') or 0
            if end < t['at']:
                end = t['at'] + NO_STOP_SPAN
            if t['at'] - MATCH_SLACK <= p['at'] <= end + MATCH_SLACK:
                cands.append(i)
        free = [i for i in cands if i not in used]
        if not free:
            added.append(p)
            continue
        i = min(free, key=lambda j: abs(taut[j]['at'] - p['at']))
        used.add(i)
        if len(cands) == 1 and p['user'] and taut[i]['user']:
            mine = votes.setdefault(p['user'], {})
            mine[taut[i]['user']] = mine.get(taut[i]['user'], 0) + 1
    rows = [dict(t, pct=100) if i in used and t['pct'] < 100 else t for i, t in enumerate(taut)]
    viewer_of = {}
    for puser, tally in votes.items():
        tuser, n = max(tally.items(), key=lambda kv: kv[1])
        if 2 * n > sum(tally.values()):
            viewer_of[puser] = tuser
    return rows, added, viewer_of


def plays(cfg, progress=None, plex_progress=None):
    """Every play by a counted viewer, as `{'sources', 'plays', 'viewers',
    'plex_only', 'plex_unmatched'}`.

    `sources` is `['plex']`, or `['tautulli', 'plex']` merged (`merge_plays`).
    `viewers` is `'all'`, or how many picked accounts count. `plex_only` is how
    many of the plays only Plex had; `plex_unmatched` how many of those are
    counted though their account couldn't be matched to a Tautulli one while
    accounts are picked: counted, because leaving a play out reads a title
    as less watched, which is the direction that deletes.

    **Both must answer.** Without Tautulli a play stopped part way is missing,
    and a show someone has started reads as never watched; without Plex the
    views Tautulli missed are. Either raises (`WatchError`), and the page reads
    every unit Unknown (P1).
    """
    src = history_source(cfg)
    allowed, _ignored = viewer_filter(cfg)
    viewers = 'all' if allowed is None else len(allowed)
    if src == 'plex':
        rows = _plex.history(cfg, progress=progress)
        if allowed is not None:
            rows = [r for r in rows if r['user'] in allowed]
        return {'sources': ['plex'], 'plays': rows, 'viewers': viewers,
                'plex_only': 0, 'plex_unmatched': 0}
    taut = _tautulli.history(cfg, progress=progress)
    plex = _plex.history(cfg, progress=plex_progress)
    rows, added, viewer_of = merge_plays(taut, plex)
    unmatched = 0
    if allowed is not None:
        rows = [r for r in rows if r['user'] in allowed]
        kept = []
        for p in added:
            who = viewer_of.get(p['user'])
            if who is None:
                unmatched += 1
                kept.append(p)
            elif who in allowed:
                kept.append(p)
        added = kept
    return {'sources': ['tautulli', 'plex'], 'plays': rows + added, 'viewers': viewers,
            'plex_only': len(added), 'plex_unmatched': unmatched}


def in_use(cfg, since):
    """What's being played now, and what's been watched since `since`, as
    `{'playing': keys, 'watched': keys}` (PRUNE P20).

    A key is `('m', movie key)`, `('s', show key, season)`, or `('s', show key,
    None)` for an episode that doesn't say its season, which stands for the
    whole show. Anyone's counts, picked or not: deleting a file someone is
    watching stops them. Plex alone is asked, since every play is one of its
    sessions and every finished view is in its history. Raises `WatchError`
    when it can't be asked, and then nothing is deleted.
    """
    def key(p):
        if p['kind'] == 'movie':
            return ('m', p['key'])
        season = p.get('season')
        return ('s', p['show'], season if isinstance(season, int) else None)
    return {'playing': {key(p) for p in _plex.now_playing(cfg)},
            'watched': {key(p) for p in _plex.history(cfg, since=since)}}


def library(cfg, progress=None, folders_progress=None):
    """`{'movies': [...], 'shows': [...]}` from every movie and show section.

    Every show gets its folders, which Plex's section listing leaves out (P12):
    the shows without one are asked for theirs, across sections, in batches."""
    movies, shows = [], []
    for sec in _plex.sections(cfg):
        if sec['type'] == 'movie':
            movies.extend(_plex.movies(cfg, sec['key'], progress=progress))
        else:
            shows.extend(_plex.shows(cfg, sec['key'], progress=progress))
    missing = [s['key'] for s in shows if not s['folders']]
    if missing:
        got = _plex.show_folders(cfg, missing, progress=folders_progress)
        for s in shows:
            if not s['folders']:
                s['folders'] = got.get(s['key']) or []
    return {'movies': movies, 'shows': shows}


def local_path(cfg, path):
    """A path as Plex spells it, as auditorr sees it (`PLEX_PATH` → `PLEX_LOCAL_PATH`,
    which falls back to `MEDIA_PATH`)."""
    from arr import _replace_path_prefix
    src = str(cfg.get('PLEX_PATH') or '').strip()
    dst = str(cfg.get('PLEX_LOCAL_PATH') or '').strip() or str(cfg.get('MEDIA_PATH') or '').strip()
    if not src:
        return path
    return _replace_path_prefix(path, src, dst)


def test_connection(cfg):
    """What Config's test button says: Plex's name and sections, each section's
    folders as auditorr sees them (and whether they're there, which is what a
    wrong mapping shows as), and Tautulli's accounts when it's set.

    Never raises. Never returns an account name: the count only."""
    out = {'plex': {'ok': False}, 'tautulli': None}
    try:
        name = _plex.server_name(cfg)
        secs = _plex.sections(cfg)
        folders = []
        for s in secs:
            for loc in s['locations']:
                mapped = local_path(cfg, loc)
                folders.append({'section': s['title'], 'type': s['type'], 'plex': loc,
                                'local': mapped, 'found': bool(mapped) and os.path.isdir(mapped)})
        out['plex'] = {'ok': True, 'server': name,
                       'movie_sections': sum(1 for s in secs if s['type'] == 'movie'),
                       'show_sections': sum(1 for s in secs if s['type'] == 'show'),
                       'folders': folders}
    except PlexError as e:
        out['plex'] = {'ok': False, 'message': str(e)}
    except Exception as e:  # noqa: BLE001 — a test button must answer
        log.warning("Plex test failed: %s", type(e).__name__)
        out['plex'] = {'ok': False, 'message': f'Unexpected error ({type(e).__name__})'}
    if history_source(cfg) == 'tautulli':
        try:
            users = _tautulli.user_names(cfg)
            out['tautulli'] = {'ok': True, 'accounts': len(users)}
        except TautulliError as e:
            out['tautulli'] = {'ok': False, 'message': str(e)}
        except Exception as e:  # noqa: BLE001
            log.warning("Tautulli test failed: %s", type(e).__name__)
            out['tautulli'] = {'ok': False, 'message': f'Unexpected error ({type(e).__name__})'}
    return out
