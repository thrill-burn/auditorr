"""Who watched what, for Prune (PRUNE §2 decision 1, P1, P6, P12).

A dispatcher like `sources/`: the page asks here, and a backend answers. Plex
says what's in the library (each movie's files, each show's folders, labels);
the plays come from Tautulli when it's configured, else from Plex's own history
(completed views only). Jellyfin or Emby would be another pair of backends.

**A play** is `{kind, key, show, season, episode, at, pct, user}`: `kind`
`'movie'` or `'episode'`, `key` the item's rating key, `show` an episode's
show's rating key, `season`/`episode` its indexes, `at` epoch seconds, `pct`
0–100, `user` the history source's account id.

**Viewers** (`PRUNE_WATCH_USERS`) are account ids prefixed by their source,
`t:` Tautulli's (plex.tv's ids) and `p:` Plex's own (the server's, the owner
is 1): the two number one person differently. A pick from the other source is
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


def plays(cfg, progress=None):
    """`(source, [play], counted_viewers)`: every play by a counted viewer.

    `counted_viewers` is `'all'`, or how many picked accounts count.
    """
    src = history_source(cfg)
    rows = _tautulli.history(cfg, progress=progress) if src == 'tautulli' \
        else _plex.history(cfg, progress=progress)
    allowed, _ignored = viewer_filter(cfg)
    if allowed is not None:
        rows = [r for r in rows if r['user'] in allowed]
    return src, rows, ('all' if allowed is None else len(allowed))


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
