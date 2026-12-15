"""Prune: library titles that are safest to delete (PRUNE, prompts/active/PRUNE.md).

A unit is a Radarr movie or one Sonarr season. On a hardlinked library deleting
it through the arr frees nothing, because a torrent holds the same inode (P3),
so a unit is closed over the torrents sharing its files, and every unit those
torrents touch merges in. This module holds what the scan records for that
(`ClaimGroups`, `UnitIndex`, `build_prune_row`), the per-torrent upload history
(P7), and the page's server half.

Nothing here runs unless Prune is on (`prune_enabled`): without a media server
every unit's watch history is unknown, and an unknown is never a candidate (P1),
so there would be nothing to build it for.
"""

import base64
import hashlib
import logging
import os
from array import array
from bisect import bisect_left

log = logging.getLogger(__name__)


def prune_enabled(cfg):
    """Prune is on when Plex is configured (P4): the scan builds its row only then."""
    return bool(str(cfg.get('PLEX_URL') or '').strip() and str(cfg.get('PLEX_TOKEN') or '').strip())


def stable_hash(text):
    """A signed 64-bit hash of `text` that is the same in every process (P5).

    Python's `hash()` of a str is salted per process, so a hash stored by one
    scan means nothing to the page after a restart. blake2b with an 8-byte
    digest is C, about a quarter of a microsecond on a path.
    """
    digest = hashlib.blake2b(text.encode('utf-8', 'surrogateescape'), digest_size=8).digest()
    return int.from_bytes(digest, 'little', signed=True)


class ClaimGroups:
    """Which torrent registrations share a file, as a union-find (P4).

    The file map keeps one claimant per path (the healthiest, `HEALTH_RANK`), so
    a cross-seed sharing a path, or a distinct-hardlink cross-seed at another
    path to the same inode, leaves no trace in the records. Prune needs every
    one of them: a unit's earnings are all its torrents' upload, and deleting it
    frees nothing while any of them still holds the bytes.

    `fetch_file_map` fills it when handed one: `add` once per registration, in
    the loop that already reads each torrent, and `union` when a path it is
    about to claim already has a claimant. The torrent walk unions the claimant
    of each further path to an inode it has seen. Nothing is added to a file-map
    entry, an inode entry or a record, so a scan with Prune off pays nothing.

    Keys are `sources.registration_key`s. `uploaded` is each registration's
    all-time upload as the listing gave it (P7's points), `hosts` its announce
    hosts, the list the source already built (never a copy).

    `last` is each registration's last activity (epoch seconds, 0 for none),
    kept only with `track_last`, through `note_last`: the one scan that records
    P14's baseline asks for it, and every other scan neither reads the field
    nor stores anything, and calls `add` as it did before P14.
    """
    __slots__ = ('_index', 'keys', '_parent', 'uploaded', 'hosts', 'last')

    def __init__(self, track_last=False):
        self._index = {}
        self.keys = []
        self._parent = array('i')
        self.uploaded = array('q')
        self.hosts = []
        self.last = array('q') if track_last else None

    def add(self, key, uploaded, hosts):
        i = self._index.get(key)
        if i is None:
            i = self._index[key] = len(self.keys)
            self.keys.append(key)
            self._parent.append(i)
            try:
                self.uploaded.append(max(0, int(uploaded or 0)))
            except (TypeError, ValueError, OverflowError):
                self.uploaded.append(0)
            self.hosts.append(hosts)
        return i

    def note_last(self, key, last):
        """A registration's last activity for P14's baseline, after its `add`.
        The first reading is kept, as `add` keeps the first figures."""
        i = self._index.get(key)
        if i is None or self.last is None or i < len(self.last):
            return
        while len(self.last) < i:
            self.last.append(0)
        try:
            self.last.append(max(0, int(last or 0)))
        except (TypeError, ValueError, OverflowError):
            self.last.append(0)

    def find(self, i):
        parent = self._parent
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(self, a_key, b_key):
        """Join the groups of two registrations. A key never added is ignored:
        it isn't a registration this scan listed, so there's nothing to join."""
        a = self._index.get(a_key)
        b = self._index.get(b_key)
        if a is None or b is None or a == b:
            return
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            # The lower index roots, so a group's root is stable in listing order.
            if ra < rb:
                self._parent[rb] = ra
            else:
                self._parent[ra] = rb

    def index_of(self, key):
        return self._index.get(key)

    def root_of(self, key):
        i = self._index.get(key)
        return None if i is None else self.find(i)

    def __len__(self):
        return len(self.keys)


def pack_int64(values):
    """An `array('q')` (or any ints) as base64 text, for a JSON row."""
    a = values if isinstance(values, array) and values.typecode == 'q' else array('q', values)
    return base64.b64encode(a.tobytes()).decode('ascii')


def unpack_int64(text):
    a = array('q')
    if text:
        a.frombytes(base64.b64decode(text))
    return a


def sorted_lookup(keys, values, k):
    """`values[i]` where `keys[i] == k` in a sorted `keys`, else None."""
    i = bisect_left(keys, k)
    if i < len(keys) and keys[i] == k:
        return values[i]
    return None


# ── Units (P5) ────────────────────────────────────────────────────────────────

_SHIFT, _BUCKETS = 48, 1 << 16


class SortedHashes:
    """Sorted 64-bit hashes with a value each, and where each value of their top
    16 bits starts, so a lookup bisects a few entries (`arr._HashIndex`'s trick,
    with a value per hash). `get(h)` is the value, or None."""
    __slots__ = ('h', 'v', '_at')

    def __init__(self, hashes, values):
        self.h = hashes if isinstance(hashes, array) else array('q', hashes)
        self.v = values if isinstance(values, array) else array('i', values)
        at = array('i', bytes(4 * (_BUCKETS + 1)))
        b = 0
        h = self.h
        for i, x in enumerate(h):
            top = (x >> _SHIFT) + (_BUCKETS >> 1)
            while b <= top:
                at[b] = i
                b += 1
        while b <= _BUCKETS:
            at[b] = len(h)
            b += 1
        self._at = at

    @classmethod
    def from_pairs(cls, hashes, values):
        order = sorted(range(len(hashes)), key=hashes.__getitem__)
        return cls(array('q', [hashes[i] for i in order]), array('i', [values[i] for i in order]))

    def get(self, x):
        top = (x >> _SHIFT) + (_BUCKETS >> 1)
        hi = self._at[top + 1]
        i = bisect_left(self.h, x, self._at[top], hi)
        if i < hi and self.h[i] == x:
            return self.v[i]
        return None

    def __len__(self):
        return len(self.h)


class UnitIndex:
    """Every arr file's Prune unit, filled by `arr.fetch_arr_managed_paths(units=…)`.

    A unit is `(connection id, service, arr id, season)`: a Radarr movie's
    season is None, a Sonarr season is Sonarr's own `seasonNumber` (B8). Each
    file is kept as a hash of its `arr.media_path_key`: Python's `hash()`,
    which the scan asks once per library file, and for a movie's files also
    `stable_hash`, which the prune row stores so the page can join a Plex part
    to its movie after a restart (P5). An episode never needs one: the page
    joins a show by its folder (P6). `added` is each unit's newest `dateAdded`,
    the arr's own ISO spelling, compared as text (the arrs write one format,
    so the newest sorts last).

    `add` runs once per arr file on the scan's arr thread, beside the walk, so
    it's kept short: a Sonarr series arrives a series at a time, and a file of
    the unit before it reuses that unit's code without building its tuple.
    """
    __slots__ = ('_code', 'units', 'added', '_h', '_u', '_s', '_su', 'by_hash', 'by_stable',
                 '_last')

    def __init__(self):
        self._code = {}
        self.units = []
        self.added = []
        self._h = array('q')
        self._u = array('i')
        self._s = array('q')
        self._su = array('i')
        self.by_hash = None
        self.by_stable = None
        self._last = (None, None, None, -1, False)

    def add(self, key, head, arr_id, season, added):
        """Record one file: `head` is `(connection id, service)`, the same
        object for every file of a connection."""
        last_head, last_id, last_season, c, movie = self._last
        if head is not last_head or arr_id != last_id or season != last_season:
            unit = head + (arr_id, season)
            c = self._code.get(unit)
            if c is None:
                c = self._code[unit] = len(self.units)
                self.units.append(unit)
                self.added.append(added or '')
            movie = head[1] == 'radarr'
            self._last = (head, arr_id, season, c, movie)
        if added and added > self.added[c]:
            self.added[c] = added
        self._h.append(hash(key))
        self._u.append(c)
        if movie:
            self._s.append(stable_hash(key))
            self._su.append(c)

    def freeze(self):
        self.by_hash = SortedHashes.from_pairs(self._h, self._u)
        self.by_stable = SortedHashes.from_pairs(self._s, self._su)
        self._h = self._u = self._s = self._su = None
        self._last = None

    def unit_of(self, key):
        return self.by_hash.get(hash(key))

    def __len__(self):
        return len(self.units)


def _iso_epoch(text):
    """An arr timestamp (`2024-05-01T12:34:56Z`, fractions optional) as epoch
    seconds, or None."""
    if not text:
        return None
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


PRUNE_ROW_VERSION = 1


class UnitSums:
    """What `unit_sums` read off the inode map: per unit code, its bytes, files,
    `held`, `seeded` bytes and `copies` (flat arrays, since a list per unit is
    ten times the room at the scan's peak), each unit's claims roots, and each
    claims root's bytes no library file links."""
    __slots__ = ('bytes', 'files', 'held', 'seeded', 'copies', 'roots', 'extra', 'secs')

    def __init__(self, n):
        self.bytes, self.files, self.held, self.seeded, self.copies = (
            array('q', bytes(8 * n)) for _ in range(5))
        self.roots = {}
        self.extra = {}
        self.secs = 0.0


def unit_sums(inode_map, duplicate_map, claims, units, media_root):
    """Prune's one pass over the inode map (P3), after the assemble (so
    `torrent_record` is set) and before the scan drops it.

    A library inode whose file an arr holds adds to its unit: its bytes, and
    the claims group of the torrent its library file is linked to. A
    torrent-tree inode no library file links adds its bytes to its claims
    group: those are freed with the torrents too.

    `held` is what a unit's delete can't free: an inode that also has a link no
    torrent of its group claims (a leftover link, C17, or an unclaimed torrent
    path), or a second library path. `copies` counts inodes Dedupe has a copy of.

    It runs at the scan's peak, with every record and the inode map alive, so
    it holds only flat arrays and the roots; `build_prune_row` does the rest
    once the scan has dropped the map.
    """
    import time
    from arr import media_path_key
    import sources
    t0 = time.monotonic()
    root = media_path_key(media_root)
    prefix = '' if root == '.' else (root if root.endswith('/') else root + '/')
    reg_key = sources.registration_key
    index_of, find = claims.index_of, claims.find
    unit_of = units.unit_of
    unit_at = units.by_hash.get
    out = UnitSums(len(units))
    b_bytes, b_files, b_held, b_seeded, b_copies = (
        out.bytes, out.files, out.held, out.seeded, out.copies)
    roots, root_extra = out.roots, out.extra
    # The claims root of the last registration asked: a torrent's inodes come
    # one after another (the walk's order), so most inodes ask the one before's.
    last_h = last_iid = last_r = None
    for info in inode_map.values():
        rel = info['media_rel_path']
        tr = info.get('torrent_record')
        r = None
        claimed = False
        if tr is not None:
            h = tr['hash']
            if h:
                claimed = True
                iid = tr['instance_id']
                if h != last_h or iid != last_iid:
                    i = index_of(reg_key(iid, h))
                    last_h, last_iid, last_r = h, iid, (None if i is None else find(i))
                r = last_r
        if rel is None:
            # A torrent-tree inode no library file links: freed with its torrent,
            # unless a leftover link keeps it.
            if r is not None and not info.get('stray_paths'):
                root_extra[r] = root_extra.get(r, 0) + info['size']
            continue
        if rel and rel[0] != '/' and '\\' not in rel:
            key = prefix + rel
        else:
            key = media_path_key(rel if os.path.isabs(rel) else os.path.join(media_root, rel))
        code = unit_at(hash(key))
        if code is None:
            # The first library path walked names the inode, and the walk's
            # order is the filesystem's, so a second link (`Film.copy.mkv`
            # beside the arr's `Film.mkv`) can be the one asked. Any path an
            # arr holds places it.
            mp = info['media_paths']
            if len(mp) > 1:
                for p in mp:
                    code = unit_of(media_path_key(p))
                    if code is not None:
                        break
            if code is None:
                continue
        size = info['size']
        b_bytes[code] += size
        b_files[code] += 1
        if claimed:
            b_seeded[code] += size
            if r is not None:
                got = roots.get(code)
                if got is None:
                    roots[code] = {r}
                else:
                    got.add(r)
        if (info['torrent_paths'] and not claimed) or info.get('stray_paths') or len(info['media_paths']) > 1:
            b_held[code] += size
        if info['key'] in duplicate_map:
            b_copies[code] += 1
    out.secs = time.monotonic() - t0
    return out


def build_prune_row(sums, claims, units, aliases=None):
    """The compact `prune` row: units, the groups they go in, and the join (P3–P5).

    From `unit_sums`' answer, after the scan has dropped the inode map, so
    nothing here adds to its peak. Units sharing a claims group are one prune
    group: a pack spanning three seasons makes the three one (P3). Each group
    lists its registrations, by key, with the tracker each announces to
    (aliases folded), and the bytes its torrents hold that no library file
    links (`extra`).

    Returns `(row, stats)`; `row` is what `/api/workflows/prune` reads.
    """
    find = claims.find
    files = sums.files
    root_extra = sums.extra
    no_roots = frozenset()
    acc_roots = sums.roots
    # Row order: by unit as the arrs listed them, which keeps a series' seasons
    # together.
    codes = [c for c in range(len(files)) if files[c]]
    row_of = {c: n for n, c in enumerate(codes)}
    # Units sharing a claims group are one prune group.
    parent = list(range(len(codes)))

    def ufind(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    owner = {}
    for n, c in enumerate(codes):
        for r in acc_roots.get(c, no_roots):
            o = owner.setdefault(r, n)
            if o != n:
                ra, rb = ufind(n), ufind(o)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
    group_of_root = {}
    groups = []
    unit_group = []
    for n in range(len(codes)):
        g = ufind(n)
        gi = group_of_root.get(g)
        if gi is None:
            gi = group_of_root[g] = len(groups)
            groups.append({'units': [], 'roots': set()})
        groups[gi]['units'].append(n)
        groups[gi]['roots'].update(acc_roots.get(codes[n], no_roots))
        unit_group.append(gi)
    # Each claims root's registrations, for the roots a group holds.
    used = {}
    for gi, g in enumerate(groups):
        for r in g['roots']:
            used[r] = gi
    regs_of = {}
    for i in range(len(claims)):
        r = find(i)
        if r in used:
            regs_of.setdefault(r, []).append(i)
    aliases = aliases or {}

    def tracker_of(i):
        for h in claims.hosts[i] or ():
            if h and h != 'Unknown':
                return aliases.get(h, h)
        return ''
    row_groups = []
    n_regs = 0
    for g in groups:
        regs = []
        extra = 0
        for r in sorted(g['roots']):
            extra += root_extra.get(r, 0)
            for i in regs_of.get(r, ()):
                regs.append([claims.keys[i], tracker_of(i)])
        n_regs += len(regs)
        row_groups.append([g['units'], regs, extra])
    row_units = []
    for n, c in enumerate(codes):
        conn_id, service, arr_id, season = units.units[c]
        row_units.append([conn_id, service, arr_id, season, sums.bytes[c], files[c], sums.held[c],
                          sums.seeded[c], sums.copies[c], _iso_epoch(units.added[c]),
                          unit_group[n]])
    # The join: every arr file's stable hash, for the units in the row.
    st = units.by_stable
    jh, ju = array('q'), array('i')
    for x, c in zip(st.h, st.v):
        n = row_of.get(c)
        if n is not None:
            jh.append(x)
            ju.append(n)
    row = {
        'version': PRUNE_ROW_VERSION,
        'units':   row_units,
        'groups':  row_groups,
        'join':    {'h': pack_int64(jh), 'u': base64.b64encode(ju.tobytes()).decode('ascii')},
    }
    stats = {'units': len(row_units), 'groups': len(row_groups), 'registrations': n_regs,
             'joined_files': len(jh)}
    return row, stats


def row_join(row):
    """The row's join as a `(hashes, unit indices)` pair for `sorted_lookup`."""
    j = (row or {}).get('join') or {}
    u = array('i')
    if j.get('u'):
        u.frombytes(base64.b64decode(j['u']))
    return unpack_int64(j.get('h')), u


# ── Upload per torrent over a window (P7) ───────────────────────────────────

import zlib  # noqa: E402
from datetime import date, timedelta  # noqa: E402

UPLOAD_KEEP_DAILY = 14
UPLOAD_KEEP_WEEKLY = 91
UPLOAD_KEEP_MONTHLY = 396
UPLOAD_WINDOWS = (7, 30, 90, 180, 365)


def encode_point(totals):
    """`{key hash: total}` as a compressed blob of interleaved int64s."""
    a = array('q')
    for k, v in totals.items():
        a.append(k)
        a.append(v)
    return zlib.compress(a.tobytes(), 1)


def decode_point(blob):
    a = array('q')
    if blob:
        a.frombytes(zlib.decompress(blob))
    return dict(zip(a[0::2], a[1::2]))


def current_totals(claims):
    """Every registration's all-time upload, by `stable_hash` of its key."""
    return {stable_hash(k): v for k, v in zip(claims.keys, claims.uploaded)}


def _kept_days(days, today):
    """Which stored days the schedule keeps (P7): every day for 14 days, the
    first of each ISO week for 13 weeks, the first of each month for a year.

    A month's first day is kept through the weekly range too, so the point that
    becomes a month's at 91 days is already there: otherwise the week's first
    day would stand in for it and be replaced when the month's came through,
    folding twice. "First" is the earliest day stored, which is the 1st once
    a point a day has been taken for a month."""
    kept = set()
    seen_week, seen_month = set(), set()
    for d in sorted(days):
        age = (today - d).days
        week = d.isocalendar()[:2]
        month = (d.year, d.month)
        first_of_week = week not in seen_week
        first_of_month = month not in seen_month
        seen_week.add(week)
        seen_month.add(month)
        if age <= UPLOAD_KEEP_DAILY:
            kept.add(d)
        elif age <= UPLOAD_KEEP_WEEKLY and first_of_week:
            kept.add(d)
        elif age <= UPLOAD_KEEP_MONTHLY and first_of_month:
            kept.add(d)
    return kept


def plan_upload_point(today, totals, stored):
    """What to write for today's point, or None when today has one (P7).

    `stored` is `[(iso day, blob)]`. Returns `{'write': {day: blob},
    'delete': [day]}`: today's point (only the registrations whose total
    changed since the points before it, absent reading as 0), and every point
    the schedule no longer keeps, folded into the next one kept, so a window's
    start still finds each registration's total. A folded point drops the
    registrations the client no longer lists.
    """
    today_s = today.isoformat()
    days = {}
    for day, blob in stored:
        try:
            days[date.fromisoformat(day)] = blob
        except (TypeError, ValueError):
            continue
    if today in days:
        return None
    merged = {}
    for d in sorted(days):
        merged.update(decode_point(days[d]))
    changed = {k: v for k, v in totals.items() if merged.get(k, 0) != v}
    write = {today_s: encode_point(changed)}
    all_days = set(days) | {today}
    kept = _kept_days(all_days, today)
    delete = []
    pending = None
    ordered = sorted(all_days)
    for d in ordered:
        point = decode_point(days[d]) if d in days else changed
        if pending is not None:
            point = {**pending, **point}
        if d in kept:
            if pending is not None:
                live = {k: v for k, v in point.items() if k in totals}
                write[d.isoformat()] = encode_point(live)
                pending = None
        else:
            delete.append(d.isoformat())
            pending = point
    return {'write': write, 'delete': delete}


def last_activity_map(claims):
    """P14's baseline: every registration's last activity as this scan read it,
    by `stable_hash` of its key. A registration the client gave none for is left
    out, and the page reads its live figure instead."""
    return {stable_hash(k): v for k, v in zip(claims.keys, claims.last) if v > 0}


def day_epoch(d):
    """A date's local midnight in epoch seconds, the client's own clock: where a
    window starting that day begins."""
    import time
    return int(time.mktime(d.timetuple()))


def _total_at(v, added, last, ws, p0):
    """`(total, estimated)`: a registration's all-time upload at `ws`, a moment
    before `p0`, when its total at `p0` was `v` (P14).

    No point reaches back past `p0`, so the client's own two dates stand in:
    nothing was uploaded before `added`, and nothing after `last`, its last
    activity as read at or after `p0`. When `last` is before `p0`, it's when the
    upload stopped, and a window starting after it holds none of `v`: a fact.
    Otherwise the upload is spread evenly from `added` to whichever comes first,
    `last` or `p0` (the lifetime average), which is an estimate. A client that
    gave no `added` leaves all of `v` inside the window, the side that keeps a
    title."""
    if v <= 0:
        return 0, False
    if not added or added <= 0:
        return 0, True
    if ws <= added:
        return 0, False
    end = last if last and 0 < last <= p0 else p0
    if ws >= end:
        return v, False
    # Below `v`, so a window's estimate is never 0: a zero is always a fact.
    return min(int(v * (ws - added) / (end - added)), v - 1), True


def upload_windows(stored, live, today, windows=UPLOAD_WINDOWS, facts=None, now=None):
    """Each registration's upload in each window, from when the history covers,
    and which figures are estimates.

    `stored` is `[(iso day, blob)]`, `live` `{key hash: all-time upload now}`.
    Returns `({window: {key hash: bytes}}, first day or None, {window: {key
    hash}})`. A registration missing at the window's start was added since, so
    all of its upload counts; one whose total went down was removed and
    re-added, and counts from zero.

    Without `facts`, a window that starts before the first point is measured
    from it, and the page says "since" that day (P1). With them (`{key hash:
    (added, last activity now, earliest last activity read)}`, epoch seconds,
    from the client), P14: the part before the first point is `_total_at`'s,
    and a registration whose last activity is before the window's start
    uploaded nothing in it, which is a fact whatever the points say (a kept
    weekly or monthly point can start days before the window). With no points
    at all, the live totals are the first point, taken `now`.
    """
    pts = []
    for day, blob in stored:
        try:
            pts.append((date.fromisoformat(day), blob))
        except (TypeError, ValueError):
            continue
    pts.sort()
    est = {w: set() for w in windows}
    if not pts and facts is None:
        return {w: {} for w in windows}, None, est
    first = pts[0][0] if pts else None
    if facts is not None:
        import time
        p0 = day_epoch(first) if first else int(now if now is not None else time.time())
    out = {}
    merged = {}
    idx = 0
    for w in sorted(windows, reverse=True):
        begin = today - timedelta(days=w)
        if first is not None:
            start = max(begin, first)
            while idx < len(pts) and pts[idx][0] <= start:
                merged.update(decode_point(pts[idx][1]))
                idx += 1
        if facts is None or (first is not None and begin >= first):
            vals = {k: (v - merged.get(k, 0) if v >= merged.get(k, 0) else v)
                    for k, v in live.items()}
        else:
            ws = day_epoch(begin)
            guessed = est[w]
            vals = {}
            for k, v in live.items():
                at_first = merged.get(k, 0) if first is not None else v
                if v < at_first:
                    vals[k] = v
                    continue
                f = facts.get(k)
                c, guess = _total_at(at_first, f[0] if f else None, f[2] if f else None, ws, p0)
                vals[k] = v - c
                if guess:
                    guessed.add(k)
        if facts is not None:
            ws = day_epoch(begin)
            guessed = est[w]
            for k, f in facts.items():
                if f[1] and 0 < f[1] < ws and k in vals:
                    vals[k] = 0
                    guessed.discard(k)
        out[w] = vals
    return out, (first.isoformat() if first else None), est


# ── The page (P1, P6, P8) ───────────────────────────────────────────────────
#
# The page's job joins what the scan stored to what's asked when the page
# opens: Plex's library and plays, the arr titles, the client's live listing
# and the upload points. It sends facts, never scores: the browser classifies
# and ranks (`pruneRules.js`), so a weight moved re-ranks at once.

def _nfc_key(path):
    import sources
    from arr import media_path_key
    return sources.nfc(media_path_key(path))


def join_watch(cfg, row, titles, tag_labels, library, plays, local_path):
    """Each unit's place in Plex, keep marks and plays (P1, P6).

    `library` is `watch.library`'s answer, `plays` `watch.plays`', `titles` the
    arr title rows, `tag_labels` `arr.fetch_arr_tag_labels`', `local_path` maps
    a Plex path to auditorr's. A movie is in Plex when one of its files is one
    of the unit's (by the row's join); a show when one of its folders is the
    series' own folder, which places every season of it. **Never by title**
    (B15). A unit Plex doesn't place is unknown, never "never watched".

    Returns `(per_unit, counts)`: per unit `{'in_plex', 'kept', 'plays'}`, with
    `kept` `'label'`, `'tag'` or None and each play `[epoch day, pct,
    episode]`; counts `{'plays', 'joined', 'joined_plex', 'elsewhere', 'unjoined',
    'movies_placed', 'shows_placed', 'shows_no_folder'}`, where `joined_plex`
    is the joined plays from Plex's history (merged beside Tautulli's, the ones
    only Plex had, P15), `elsewhere` is
    a play of something Plex has that isn't a unit on disk (no arr holds it,
    or its season has no files) and `unjoined` one whose item Plex no longer
    lists (re-matched or deleted). `*_placed` are Plex's items found on disk
    (a movie by a file, a show by its series' folder) and `shows_no_folder`
    the shows Plex gave no folder at all, which no series can be found by
    (P12: every show read so before the folders were asked for).
    """
    from arr import media_path_key
    units = row.get('units') or []
    n = len(units)
    per = [{'in_plex': False, 'kept': None, 'plays': []} for _ in range(n)]
    hashes, idx = row_join(row)
    label = str(cfg.get('PRUNE_KEEP_LABEL') or '').strip().lower()
    tag = str(cfg.get('PRUNE_KEEP_TAG') or '').strip().lower()

    # The arr's keep tag, by title.
    unit_of_title = {}
    series_seasons = {}
    for i, u in enumerate(units):
        conn_id, service, arr_id, season = u[0], u[1], u[2], u[3]
        unit_of_title.setdefault((conn_id, service, arr_id), []).append(i)
        if service == 'sonarr':
            series_seasons.setdefault((conn_id, arr_id), {})[season] = i
    folder_series = {}
    for t in titles or []:
        key = (t.get('connection_id'), t.get('service'), t.get('arr_id'))
        if tag and t.get('tags'):
            labels = (tag_labels or {}).get(t.get('connection_id')) or {}
            if any(str(labels.get(tid, '')).strip().lower() == tag for tid in t['tags']):
                for i in unit_of_title.get(key, ()):
                    per[i]['kept'] = 'tag'
        if t.get('service') == 'sonarr' and t.get('folder'):
            folder_series[_nfc_key(t['folder'])] = (t.get('connection_id'), t.get('arr_id'))

    def has_label(item):
        return bool(label) and any(str(x).strip().lower() == label for x in item.get('labels') or ())

    movie_unit, movie_known = {}, set()
    for m in (library or {}).get('movies') or []:
        movie_known.add(m['key'])
        hit = None
        for f in m.get('files') or ():
            hit = sorted_lookup(hashes, idx, stable_hash(media_path_key(local_path(f))))
            if hit is not None:
                break
        if hit is None:
            continue
        movie_unit[m['key']] = hit
        per[hit]['in_plex'] = True
        if has_label(m) and per[hit]['kept'] is None:
            per[hit]['kept'] = 'label'
    show_series, show_known = {}, set()
    no_folder = 0
    for s in (library or {}).get('shows') or []:
        show_known.add(s['key'])
        ser = None
        if not s.get('folders'):
            no_folder += 1
        for f in s.get('folders') or ():
            ser = folder_series.get(_nfc_key(local_path(f)))
            if ser is not None:
                break
        if ser is None:
            continue
        show_series[s['key']] = ser
        for i in series_seasons.get(ser, {}).values():
            per[i]['in_plex'] = True
            if has_label(s) and per[i]['kept'] is None:
                per[i]['kept'] = 'label'

    counts = {'plays': len(plays or ()), 'joined': 0, 'joined_plex': 0, 'elsewhere': 0,
              'unjoined': 0, 'movies_placed': len(movie_unit), 'shows_placed': len(show_series),
              'shows_no_folder': no_folder}
    for p in plays or ():
        if p['kind'] == 'movie':
            i = movie_unit.get(p['key'])
            if i is None:
                counts['elsewhere' if p['key'] in movie_known else 'unjoined'] += 1
                continue
            ep = None
        else:
            ser = show_series.get(p['show'])
            if ser is None:
                counts['elsewhere' if p['show'] in show_known else 'unjoined'] += 1
                continue
            i = series_seasons.get(ser, {}).get(p['season'])
            if i is None:
                counts['elsewhere'] += 1
                continue
            ep = p['episode']
        per[i]['plays'].append([p['at'] // 86400, p['pct'], ep])
        counts['joined'] += 1
        if p.get('src') == 'plex':
            counts['joined_plex'] += 1
    for u in per:
        u['plays'].sort()
    return per, counts


def _epoch(v):
    try:
        v = int(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if v > 0 else None


def torrent_facts(row, live_rows, points, today, windows=UPLOAD_WINDOWS, baseline=None):
    """Each group's registrations with what the client says now (P1, P7, P14).

    `live_rows` is `sources.list_torrents_detailed`' rows, or None when the
    client couldn't be asked in full: then every registration is `unknown` and
    the page protects every unit holding one (its H&R minimum can't be
    checked). A registration the client no longer lists is `gone`.

    `baseline` is `db_load_upload_baseline()`'s `(day, blob)`: each
    registration's last activity as the scan that took it read it (P14). It's
    used only when taken on or after the first point's day, since a reading
    from before it can't say when the upload before the point stopped.

    Returns `(groups, first_day)`: per group `{'units', 'extra', 'regs'}`, each
    reg `{'tracker', 'state', 'uploaded', 'seeding_time', 'added_on',
    'last_activity', 'seeders', 'up', 'est'}` (`up` the upload in each window,
    in `windows` order, and `est` whether each is partly an estimate), and the
    first day the upload history covers.
    """
    import sources
    live = None
    if live_rows is not None:
        live = {}
        for r in live_rows:
            live[sources.registration_key(r.get('instance_id'), r.get('hash'))] = r
    up, first, est = ({}, None, {})
    if live is not None:
        early = {}
        days = [d for d, _blob in points]
        if baseline and (not days or baseline[0] >= min(days)):
            early = decode_point(baseline[1])
        totals, facts = {}, {}
        for k, r in live.items():
            h = stable_hash(k)
            try:
                totals[h] = max(0, int(r.get('uploaded') or 0))
            except (TypeError, ValueError):
                continue
            last = _epoch(r.get('last_activity'))
            seen = early.get(h)
            facts[h] = (_epoch(r.get('added_on')), last,
                        min(seen, last) if seen and last else (seen or last))
        up, first, est = upload_windows(points, totals, today, windows, facts=facts)
    out = []
    for g in row.get('groups') or []:
        regs = []
        for key, tracker in g[1]:
            if live is None:
                regs.append({'tracker': tracker, 'unknown': True})
                continue
            r = live.get(key)
            if r is None:
                regs.append({'tracker': tracker, 'gone': True})
                continue
            h = stable_hash(key)
            regs.append({
                'tracker':       tracker,
                'state':         r.get('state'),
                'uploaded':      r.get('uploaded'),
                'seeding_time':  r.get('seeding_time'),
                'added_on':      r.get('added_on'),
                'last_activity': r.get('last_activity'),
                'seeders':       r.get('num_complete'),
                'up':            [up.get(w, {}).get(h) for w in windows],
                'est':           [h in est.get(w, ()) for w in windows],
            })
        out.append({'units': g[0], 'extra': g[2], 'regs': regs})
    return out, first


def unit_rows(row, titles, watch_per, links=None):
    """The page's unit list: the row's facts, the arr's title and the watch join.

    `links` is `{connection id: arr.link_base(conn)}`: each unit's link to its
    title in the arr is built here from it, as Triage builds its own."""
    by_title = {(t.get('connection_id'), t.get('service'), t.get('arr_id')): t
                for t in titles or []}
    links = links or {}
    out = []
    for i, u in enumerate(row.get('units') or []):
        conn_id, service, arr_id, season, bytes_, files, held, seeded, copies, added, group = u
        t = by_title.get((conn_id, service, arr_id)) or {}
        w = watch_per[i] if watch_per is not None else None
        base = links.get(conn_id)
        link = (base + ('/movie/' if service == 'radarr' else '/series/')
                + str(t.get('title_slug') or arr_id)) if base else None
        out.append({
            'service': service, 'connection_id': conn_id, 'arr_id': arr_id, 'season': season,
            'title': t.get('title') or None, 'year': t.get('year'),
            'status': t.get('status') or None,
            'monitored': t.get('monitored') if t else None, 'link': link,
            'bytes': bytes_, 'files': files, 'held': held, 'seeded': seeded, 'copies': copies,
            'added': added, 'group': group,
            'in_plex': None if w is None else w['in_plex'],
            'kept': None if w is None else w['kept'],
            'plays': [] if w is None else w['plays'],
        })
    return out
