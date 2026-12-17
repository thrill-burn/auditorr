"""Plex, for Prune (PRUNE P6): what's in the library, and (without Tautulli) who watched it.

Asked for little: each movie's files and labels, each show's folders and labels,
the server's accounts, and its own history. **Episodes are never listed**: a
play carries its show's key and its season index, which is all a season unit
needs.

**A show's folder isn't in the section listing (P12).** `/library/sections/{k}/all`
gives a movie its files but a show no `Location`; only the show's own metadata
has one. `show_folders` asks for it, many shows a call.

Every answer is JSON (`Accept: application/json`) and every listing is paged
with `X-Plex-Container-Start`/`-Size`, so a large library is many small answers.
No address or token is ever logged: a failure logs its exception's type.

**The one thing written is Leaving Soon (P21)**: the collections auditorr makes
for the page's top candidates, at the end of this file.
"""

import logging
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)

PAGE = 500
METADATA_BATCH = 100
TIMEOUT = 30
_HEADERS = {
    'Accept': 'application/json',
    'X-Plex-Product': 'auditorr',
    'X-Plex-Client-Identifier': 'auditorr-prune',
}


class PlexError(Exception):
    """Plex couldn't be asked, or answered something that isn't Plex."""


class PlexMissing(PlexError):
    """Plex answered 404: what was asked for isn't there (any more)."""


def _base(cfg):
    base = str(cfg.get('PLEX_URL') or '').strip().rstrip('/')
    if not base:
        raise PlexError('Plex is not configured')
    return base


def _call(cfg, method, path, params, headers, session):
    headers = dict(_HEADERS, **{'X-Plex-Token': str(cfg.get('PLEX_TOKEN') or '')}, **headers)
    call = getattr(session or requests, method)
    try:
        r = call(_base(cfg) + path, params=params or {}, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise PlexError(f'Could not reach Plex ({type(e).__name__})') from e
    if r.status_code == 401:
        raise PlexError('Plex refused the token (401)')
    if r.status_code == 404:
        raise PlexMissing('Plex answered HTTP 404')
    if r.status_code >= 400:
        raise PlexError(f'Plex answered HTTP {r.status_code}')
    return r


def _get(cfg, path, params=None, start=None, size=None, session=None):
    headers = {}
    if start is not None:
        headers['X-Plex-Container-Start'] = str(start)
        headers['X-Plex-Container-Size'] = str(size or PAGE)
    r = _call(cfg, 'get', path, params, headers, session)
    try:
        body = r.json()
    except ValueError as e:
        raise PlexError('Plex answered something that is not JSON') from e
    mc = body.get('MediaContainer') if isinstance(body, dict) else None
    if not isinstance(mc, dict):
        raise PlexError('Plex answered without a MediaContainer')
    return mc


def _paged(cfg, path, key, params=None, progress=None, session=None):
    """Every item of a paged listing. `key` is the MediaContainer list
    (`Metadata`, `Directory`, `Account`)."""
    out = []
    start = 0
    while True:
        mc = _get(cfg, path, params, start=start, size=PAGE, session=session)
        items = mc.get(key) or []
        out.extend(items)
        total = mc.get('totalSize')
        if progress:
            progress(len(out), total)
        if not items or len(items) < PAGE or (isinstance(total, int) and len(out) >= total):
            return out
        start += len(items)


def server_name(cfg, session=None):
    mc = _get(cfg, '/', session=session)
    return mc.get('friendlyName') or ''


def sections(cfg, session=None):
    """`[{key, type, title, locations}]` for the movie and show sections."""
    mc = _get(cfg, '/library/sections', session=session)
    out = []
    for d in mc.get('Directory') or []:
        if d.get('type') in ('movie', 'show'):
            out.append({'key': str(d.get('key')), 'type': d.get('type'),
                        'title': d.get('title') or '',
                        'locations': [loc.get('path') for loc in d.get('Location') or []
                                      if loc.get('path')]})
    return out


def _labels(item):
    return [str(t.get('tag')) for t in item.get('Label') or [] if t.get('tag')]


def movies(cfg, section_key, progress=None, session=None):
    """`[{key, files, labels, added}]` for a movie section."""
    out = []
    for m in _paged(cfg, f'/library/sections/{section_key}/all', 'Metadata',
                    params={'type': 1}, progress=progress, session=session):
        files = [p.get('file') for media in m.get('Media') or []
                 for p in media.get('Part') or [] if p.get('file')]
        out.append({'key': str(m.get('ratingKey')), 'files': files, 'labels': _labels(m),
                    'added': m.get('addedAt')})
    return out


def _locations(item):
    return [loc.get('path') for loc in item.get('Location') or [] if loc.get('path')]


def shows(cfg, section_key, progress=None, session=None):
    """`[{key, folders, labels, added}]` for a show section.

    `folders` is empty as Plex lists them (P12): `show_folders` fills it. A
    listing that does carry `Location` is read, so a server that sends it is
    asked nothing more."""
    out = []
    for s in _paged(cfg, f'/library/sections/{section_key}/all', 'Metadata',
                    params={'type': 2}, progress=progress, session=session):
        out.append({'key': str(s.get('ratingKey')), 'folders': _locations(s),
                    'labels': _labels(s), 'added': s.get('addedAt')})
    return out


def show_folders(cfg, keys, progress=None, session=None):
    """`{key: [folder]}` for shows, from their own metadata (P12).

    `/library/metadata/{k1,k2,…}` answers for several items at once, so this
    is one call per `METADATA_BATCH` shows. A show the answer leaves out is
    left out here too: its series stays unplaced, so its seasons read Unknown,
    never unwatched (P1).
    """
    keys = [str(k) for k in keys if k]
    out = {}
    for i in range(0, len(keys), METADATA_BATCH):
        batch = keys[i:i + METADATA_BATCH]
        mc = _get(cfg, '/library/metadata/' + ','.join(quote(k, safe='') for k in batch),
                  session=session)
        for item in mc.get('Metadata') or []:
            out[str(item.get('ratingKey'))] = _locations(item)
        if progress:
            progress(min(i + METADATA_BATCH, len(keys)), len(keys))
    return out


def accounts(cfg, session=None):
    """`[{id, name}]`: the server's accounts. Ids are Plex's own (the owner is 1)."""
    mc = _get(cfg, '/accounts', session=session)
    out = []
    for a in mc.get('Account') or []:
        if a.get('id') is None:
            continue
        out.append({'id': str(a.get('id')), 'name': a.get('name') or ''})
    return out


def _rating_key(text):
    """`/library/metadata/123` (or `123`) as `'123'`."""
    text = str(text or '')
    return text.rsplit('/', 1)[-1] if text else ''


def now_playing(cfg, session=None):
    """Everything being played right now, by anyone, as `[{kind, key, show, season}]`.

    `season` is None for an episode whose session doesn't say, which the caller
    reads as the whole show."""
    mc = _get(cfg, '/status/sessions', session=session)
    out = []
    for m in mc.get('Metadata') or []:
        kind = m.get('type')
        if kind not in ('movie', 'episode'):
            continue
        out.append({
            'kind':   kind,
            'key':    _rating_key(m.get('ratingKey') or m.get('key')),
            'show':   _rating_key(m.get('grandparentRatingKey') or m.get('grandparentKey')),
            'season': m.get('parentIndex'),
        })
    return out


def history(cfg, progress=None, session=None, since=None):
    """Every completed view Plex recorded, as plays (see `watch.Play`), or only
    those from `since` (epoch seconds) on.

    Plex's history lists finished views only, so each is 100%; the page says
    *Abandoned* and *In progress* need Tautulli. It's read beside Tautulli's
    too (P15): Plex records a view whether or not Tautulli was running, and
    keeps it against the item's guid, not its rating key, so a show added
    again since should still join under its new key.
    """
    out = []
    params = {'sort': 'viewedAt:desc'}
    if since is not None:
        # Plex's filter spelling: `viewedAt>=n`, its `>` part of the name.
        params['viewedAt>'] = int(since)
    for h in _paged(cfg, '/status/sessions/history/all', 'Metadata',
                    params=params, progress=progress, session=session):
        kind = h.get('type')
        if kind not in ('movie', 'episode'):
            continue
        at = h.get('viewedAt')
        if not isinstance(at, (int, float)) or (since is not None and at < since):
            continue
        out.append({
            'kind':    kind,
            'key':     _rating_key(h.get('ratingKey') or h.get('key')),
            'show':    _rating_key(h.get('grandparentKey')) if kind == 'episode' else '',
            'season':  h.get('parentIndex') if kind == 'episode' else None,
            'episode': h.get('index') if kind == 'episode' else None,
            'at':      int(at),
            'pct':     100,
            'user':    str(h.get('accountID')) if h.get('accountID') is not None else '',
            'src':     'plex',
        })
    return out


# ── Leaving Soon (PRUNE P21) ─────────────────────────────────────────────────
#
# The only calls that change anything in Plex: a collection auditorr makes, the
# items in it, its description and its place on Home. Each is the one call Plex
# Web makes for it (python-plexapi's `Collection` makes the same ones). A
# collection auditorr didn't make is never touched.

WRITE_BATCH = 100
# Plex's search types: what a collection holds.
COLLECTION_TYPE = {'movie': 1, 'season': 3}
_COLLECTION_ITEM = 18


def _send(cfg, method, path, params=None, session=None):
    """A POST, PUT or DELETE: the MediaContainer when Plex answers with one, else
    None (it answers some writes with nothing)."""
    r = _call(cfg, method, path, params, {}, session)
    try:
        body = r.json()
    except ValueError:
        return None
    mc = body.get('MediaContainer') if isinstance(body, dict) else None
    return mc if isinstance(mc, dict) else None


def machine_id(cfg, session=None):
    """The server's own id, which an item's address in a write names."""
    mid = _get(cfg, '/', session=session).get('machineIdentifier')
    if not mid:
        raise PlexError("Plex didn't say which server it is")
    return str(mid)


def _section(item, mc):
    s = item.get('librarySectionID', mc.get('librarySectionID'))
    return str(s) if s not in (None, '') else None


def items(cfg, keys, session=None):
    """`{key: {type, section}}` for library items by rating key, many a call. An
    item Plex doesn't have is left out: a batch that 404s is asked one at a time."""
    keys = list(dict.fromkeys(str(k) for k in keys if k))
    out = {}

    def ask(batch):
        mc = _get(cfg, '/library/metadata/' + ','.join(quote(k, safe='') for k in batch), session=session)
        for it in mc.get('Metadata') or []:
            if it.get('ratingKey') is not None:
                out[str(it['ratingKey'])] = {'type': it.get('type'), 'section': _section(it, mc)}
    for i in range(0, len(keys), METADATA_BATCH):
        batch = keys[i:i + METADATA_BATCH]
        try:
            ask(batch)
        except PlexMissing:
            for k in batch if len(batch) > 1 else ():
                try:
                    ask([k])
                except PlexMissing:
                    pass
    return out


def seasons(cfg, show_key, session=None):
    """`[{key, index, section}]`: a show's seasons, [] when Plex no longer has it."""
    try:
        mc = _get(cfg, f'/library/metadata/{quote(str(show_key), safe="")}/children',
                  params={'excludeAllLeaves': 1}, session=session)
    except PlexMissing:
        return []
    return [{'key': str(s['ratingKey']), 'index': s.get('index'), 'section': _section(s, mc)}
            for s in mc.get('Metadata') or []
            if s.get('type') == 'season' and s.get('ratingKey') is not None]


def _uri(mid, keys):
    return f"server://{mid}/com.plexapp.plugins.library/library/metadata/{','.join(keys)}"


def collection_create(cfg, mid, section, kind, title, keys, session=None):
    """A new collection in `section` holding `keys` (all of `kind`); its rating key."""
    mc = _send(cfg, 'post', '/library/collections',
               {'type': COLLECTION_TYPE[kind], 'title': title, 'smart': 0, 'sectionId': section,
                'uri': _uri(mid, keys[:WRITE_BATCH])}, session=session)
    made = (mc or {}).get('Metadata') or []
    key = made[0].get('ratingKey') if made else None
    if key is None:
        raise PlexError("Plex didn't say what it called the new collection")
    key = str(key)
    if len(keys) > WRITE_BATCH:
        collection_add(cfg, mid, key, keys[WRITE_BATCH:], session=session)
    return key


def collection_items(cfg, key, session=None):
    """The rating keys a collection holds, or None when Plex doesn't have it any more."""
    try:
        rows = _paged(cfg, f'/library/collections/{quote(key, safe="")}/children', 'Metadata',
                      session=session)
    except PlexMissing:
        return None
    return [str(r['ratingKey']) for r in rows if r.get('ratingKey') is not None]


def collection_add(cfg, mid, key, keys, session=None):
    for i in range(0, len(keys), WRITE_BATCH):
        _send(cfg, 'put', f'/library/collections/{quote(key, safe="")}/items',
              {'uri': _uri(mid, keys[i:i + WRITE_BATCH])}, session=session)


def collection_remove(cfg, key, item, session=None):
    """Take one item out; one that's already out is out."""
    try:
        _send(cfg, 'delete', f'/library/collections/{quote(key, safe="")}/items/{quote(item, safe="")}',
              session=session)
    except PlexMissing:
        pass


def collection_delete(cfg, key, session=None):
    """Delete a collection (never its items); one that's already gone is gone."""
    try:
        _send(cfg, 'delete', f'/library/collections/{quote(key, safe="")}', session=session)
    except PlexMissing:
        pass


def collection_describe(cfg, section, key, text, session=None):
    """Set a collection's description, locked so Plex's agents leave it."""
    _send(cfg, 'put', f'/library/sections/{quote(section, safe="")}/all',
          {'type': _COLLECTION_ITEM, 'id': key, 'summary.value': text, 'summary.locked': 1},
          session=session)


def collection_pin(cfg, section, key, session=None):
    """Show a collection as a row on the library's Recommended, the owner's Home
    and every shared user's Home. Plex needs Plex Pass on the server's owner."""
    _send(cfg, 'post', f'/hubs/sections/{quote(section, safe="")}/manage',
          {'metadataItemId': key, 'promotedToRecommended': 1, 'promotedToOwnHome': 1,
           'promotedToSharedHome': 1}, session=session)
