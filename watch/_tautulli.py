"""Tautulli, for Prune: every play, with when, who, and how far (PRUNE §2 decision 1).

`get_history` is paged (`start`, `length`) and grouped (`grouping=1`, so a
paused-and-resumed play is one row), newest first. A row carries the item's
`rating_key`, and for an episode its show's (`grandparent_rating_key`) and its
season and episode index, which is what joins it to a season unit without
asking Plex about the episode. `percent_complete` is how far the play got.

**A rating key is the one Plex had on the day of the play.** Plex gives a
show a new one when it's removed and added again, so Tautulli's older plays of
it name a show Plex no longer lists (`unjoined` on the page). Plex's own history
keeps views by guid, which is one reason both are read (P15).

No address or key is logged: a failure logs its exception's type.
"""

import logging

import requests

log = logging.getLogger(__name__)

PAGE = 1000
TIMEOUT = 30


class TautulliError(Exception):
    """Tautulli couldn't be asked, or didn't answer `success`."""


def _cmd(cfg, cmd, session=None, **params):
    base = str(cfg.get('TAUTULLI_URL') or '').strip().rstrip('/')
    if not base:
        raise TautulliError('Tautulli is not configured')
    q = dict(params, apikey=str(cfg.get('TAUTULLI_API_KEY') or ''), cmd=cmd)
    getter = (session or requests).get
    try:
        r = getter(base + '/api/v2', params=q, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise TautulliError(f'Could not reach Tautulli ({type(e).__name__})') from e
    if r.status_code == 401:
        raise TautulliError('Tautulli refused the API key (401)')
    if r.status_code >= 400:
        raise TautulliError(f'Tautulli answered HTTP {r.status_code}')
    try:
        body = r.json()
    except ValueError as e:
        raise TautulliError('Tautulli answered something that is not JSON') from e
    resp = body.get('response') if isinstance(body, dict) else None
    if not isinstance(resp, dict) or resp.get('result') != 'success':
        msg = (resp or {}).get('message') if isinstance(resp, dict) else None
        # Tautulli's message says what was wrong ("Invalid apikey"), and it never
        # carries the key itself.
        raise TautulliError(f'Tautulli refused: {str(msg)[:120]}' if msg else 'Tautulli refused')
    return resp.get('data')


def user_names(cfg, session=None):
    """`[{id, name}]`. Tautulli's user ids are plex.tv's, not the server's."""
    data = _cmd(cfg, 'get_user_names', session=session)
    out = []
    for u in data or []:
        if not isinstance(u, dict) or u.get('user_id') is None:
            continue
        out.append({'id': str(u.get('user_id')), 'name': u.get('friendly_name') or ''})
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def history(cfg, progress=None, session=None):
    """Every movie and episode play, as plays (see `watch.Play`)."""
    out = []
    start = 0
    total = None
    while True:
        data = _cmd(cfg, 'get_history', session=session, grouping=1, start=start, length=PAGE,
                    order_column='date', order_dir='desc')
        rows = (data or {}).get('data') if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise TautulliError('Tautulli answered get_history without rows')
        if total is None:
            total = _int((data or {}).get('recordsFiltered'))
        for h in rows:
            kind = h.get('media_type')
            if kind not in ('movie', 'episode'):
                continue
            at = _int(h.get('date'))
            if at is None:
                continue
            pct = _int(h.get('percent_complete'))
            out.append({
                'kind':    kind,
                'key':     str(h.get('rating_key') or ''),
                'show':    str(h.get('grandparent_rating_key') or '') if kind == 'episode' else '',
                'season':  _int(h.get('parent_media_index')) if kind == 'episode' else None,
                'episode': _int(h.get('media_index')) if kind == 'episode' else None,
                'at':      at,
                'pct':     max(0, min(100, pct)) if pct is not None else 0,
                'user':    str(h.get('user_id')) if h.get('user_id') is not None else '',
                'src':     'tautulli',
                # When the (grouped) play last stopped, which is how Plex's own
                # record of the same viewing is recognised (`watch.merge_plays`).
                'until':   _int(h.get('stopped')),
            })
        start += len(rows)
        if progress:
            progress(start, total)
        if not rows or len(rows) < PAGE or (total is not None and start >= total):
            return out
