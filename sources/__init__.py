"""
Torrent source dispatcher. Reads TORRENT_SOURCE from cfg and delegates
to the appropriate backend (_qbit or _qui).

Each backend implements:
  fetch_file_map(cfg)          -> (file_map, sorted_trackers, tracker_snapshot, report)
  test_connection(payload)     -> {'ok': bool, 'version': str|None, 'error': str|None, 'instances': [...]}
  connection_info(cfg)         -> {'version': str|None, 'instance_summary': str, 'instances': [...]}
  fetch_save_path_hint(payload)-> {'save_path': str|None, 'version': str|None, 'torrent_count': int, 'seeding_size': int, 'instances': [...]}
  fetch_torrent_details(cfg, items) -> {registration key: {'uploaded', 'ratio', 'added_on', 'tracker_health', 'tracker_msg'}}
  remove_torrents(cfg, items, delete_files=True) -> int (count submitted for deletion)
  list_torrents(cfg) -> ([rows], report)
  fetch_torrent_file_paths(cfg, items) -> {registration key: [paths] | None}   # None = could not ask

**Absence is reportable.** Every primitive here answers two different questions
and must never collapse them: "the client says there is nothing" and "the client
could not be asked". An empty collection means the former only. The latter is
carried by an explicit `None` (per torrent) or by the `report` dict (per scan).

**Completion is a third answer, not a second vocabulary.** `status` says what
the client is *doing* ('Seeding' / 'Downloading' / 'Paused'); it has never said
whether the payload is *whole*, and a paused incomplete torrent is
indistinguishable from a paused complete one by state string alone. `torrent_complete`
answers that separately, tri-state, and its "could not determine" is the same
`None` the primitives above use.

**A hash is not an identity; a registration is** (S05, the 2026-09-10 outside
review). The same torrent can legitimately be registered on two qui instances,
at two save paths, with independent removal intent — and everything here keyed
on the infohash alone, so the second registration was dropped from the listing
with nothing saying so. The identity is `(instance_id, hash)`, spelled by
`registration_key`; `instance_id` is `None` for qbit, which has one client, and
the key is then the bare hash so every qbit answer is unchanged. A caller that
cannot name an instance for a hash registered more than once **refuses rather
than guessing** — the same rule as "could not ask", one layer up.
"""

import logging
import os
import re
import posixpath
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout

log = logging.getLogger(__name__)


class SourceConnectionError(Exception):
    """Raised by backends when they cannot connect or authenticate."""


# ---------------------------------------------------------------------------
# Source report — the per-scan "how completely could we ask" channel
# ---------------------------------------------------------------------------

# Notes are diagnostic strings for the debug report and the UI. Bounded because
# the natural thing to write is one per torrent, and a 15k-torrent client with a
# flaky WebUI would otherwise put 15k strings into an app_meta row.
_MAX_REPORT_NOTES = 10


def new_source_report(source):
    """A fresh per-scan completeness report.

    `fetch_file_map` and `list_torrents` fill this in as they go, and the audit
    persists it. Every field answers some form of "what could we not see":

      torrent_count       torrents the client listed (0 is a real answer)
      file_map_size       paths the map ended up claiming
      listing_failures    torrents whose per-file listing could not be fetched
      listing_recovered   of those, how many were claimed from disk instead
      listing_unresolved  of those, how many are still unaccounted for — these
                          are the files that will read as orphaned without ever
                          having been asked about
      instances_*         qui only; qbit reports a single instance
      partial             the scan is known-incomplete for any reason at all

    Two more answer a different question — not "what could we not see" but
    "which of these torrents is not finished". They live here rather than in a
    parallel channel because an unfinished download is a third answer alongside
    "could not ask" and "no files", and every consumer that reads one reads the
    other:

      incomplete_torrents  the client says the payload is not whole yet
      completion_unknown   the client exposed no usable completion field

    And two count what `torrent_count` does not (S05). **`torrent_count` is
    registrations** — one per (instance, hash), in `fetch_file_map` *and* in
    `list_torrents`, which used to disagree: the first summed per instance while
    the second de-duplicated globally, so one hash on two instances counted 2
    against 1 in the guard's own inputs. The other two say how much of that is
    one torrent seen twice:

      distinct_torrents   distinct infohashes across every instance
      multi_registered    hashes registered on more than one instance

    And one for the other per-torrent call:

      tracker_failures    torrents whose tracker list could not be fetched,
                          asked for twice (`retry_tracker_lists`).
                          Their upload is filed under `Unknown`, which is also
                          the real answer for a torrent with no tracker URL, so
                          the upload snapshot carries the count as
                          `_trackers_unanswered` and `compute_upload_stats`
                          leaves that snapshot out. It does not set `partial`:
                          the file claims don't depend on it.
    """
    return {
        'source':              source,
        'torrent_count':       0,
        'distinct_torrents':   0,
        'multi_registered':    0,
        'file_map_size':       0,
        'tracker_failures':    0,
        'listing_failures':    0,
        'listing_recovered':   0,
        'listing_unresolved':  0,
        'incomplete_torrents': 0,
        'completion_unknown':  0,
        'instances_total':     0,
        'instances_ok':        0,
        'instances_failed':    [],
        'partial':             False,
        'notes':               [],
    }


def registration_key(instance_id, torrent_hash):
    """The identity of one torrent **registration** (S05).

    A hash names a payload; a registration is a hash *on a client*. The same
    torrent can sit on two qui instances at two save paths and be removed from
    one without the other, so every map that used to be keyed by hash — live
    listings, file-path lookups, detail lookups, removal receipts, cross-seed
    groups — is keyed by this instead.

    **`None` gives the bare hash back.** qbit has one client and reports
    `instance_id: None`, so its keys are byte-identical to what they were, and
    so are the wire shapes an older frontend bundle reads.

    The key carries an instance id and a full infohash, so it is **never put in
    a log line**: `debug._TOKEN_RE` redacts at 24 characters, which a 40-char
    infohash clears — but the prefix an operator would actually find useful sits
    under it and would print in the clear. Logs carry counts and instance ids.
    """
    return str(torrent_hash) if instance_id is None else f"{instance_id}:{torrent_hash}"


def report_note(report, message):
    """Record a diagnostic note on a source report (bounded, de-duplicated)."""
    if report is None:
        return
    notes = report.setdefault('notes', [])
    if message not in notes and len(notes) < _MAX_REPORT_NOTES:
        notes.append(message)


def mark_trackers_unanswered(snapshot, report, torrent_total, label):
    """Mark an upload snapshot whose tracker attribution is incomplete.

    A torrent whose tracker list could not be fetched has its cumulative upload
    filed under `Unknown`, so its tracker's total dips for this scan and comes
    back on the next. `compute_upload_stats` skips a negative delta as a counter
    reset and then counts the return in full: a startup scan with a few hundred
    failed tracker calls read as terabytes uploaded in one afternoon, where
    under a hundred GB was real. The key tells it to leave the snapshot out.

    Sparse: written only when something failed, so a healthy scan's snapshot is
    unchanged. A count, never a hash (the report reaches /api/debug/report).
    """
    failed = report.get('tracker_failures', 0)
    if not failed:
        return
    snapshot['_trackers_unanswered'] = failed
    log.warning('%s: tracker list failed for %d of %d torrent(s); this scan is left out '
                'of the upload stats', label, failed, torrent_total)
    report_note(report, f"tracker list failed for {failed} of {torrent_total} torrents; "
                        f"this scan is left out of the upload stats")


# The most the second ask for failed tracker lists may add to a scan, in
# seconds. A call still running then stays failed, and one not yet started is
# never made.
TRACKER_RETRY_SECS = 60


def retry_tracker_lists(keys, ask, workers):
    """`{key: answer}` for the failed tracker lists that answer when asked again.

    A failed tracker call files its torrent under `Unknown` for the scan, so its
    tracker's figures on the Trackers page read low until the next scan
    (2026-11-23). A failure is nearly always a timeout while the client was busy,
    and the first pass's calls are what kept it busy, so each backend asks once
    more for the failed ones after that pass ends. Not inside it: a client that's
    down would wait out every call's timeout twice. The second pass is held to
    `TRACKER_RETRY_SECS` in all.

    `ask(key)` returns the backend's own answer and raises when the call fails.
    A key that fails again, or doesn't answer in time, is left out, and the
    backend counts it in `tracker_failures` as before.
    """
    keys = list(keys)
    if not keys:
        return {}
    answered = {}
    pool = ThreadPoolExecutor(max_workers=max(1, min(workers, len(keys))))
    futures = {pool.submit(ask, k): k for k in keys}
    try:
        for future in as_completed(futures, timeout=TRACKER_RETRY_SECS):
            try:
                answered[futures[future]] = future.result()
            except Exception:
                pass
    except FuturesTimeout:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return answered


def report_instance_failure(report, name, reason):
    """Record an instance that could not be listed, and mark the scan partial."""
    if report is None:
        return
    report.setdefault('instances_failed', []).append(
        {'name': str(name), 'reason': str(reason)[:300]})
    report['partial'] = True


# ---------------------------------------------------------------------------
# Completion — is this torrent's payload whole?
# ---------------------------------------------------------------------------

# qBittorrent's "Append .!qB extension to incomplete files" option. Off by
# default and absent from TRaSH's layout, so most installs never see it; where
# it is on, the on-disk name carries the suffix while the file listing reports
# the final name, path equality fails, and a file being actively written reads
# as an orphan with a green "frees X" beside it (CLEANUP C4a).
INCOMPLETE_SUFFIX = '.!qB'


# ---------------------------------------------------------------------------
# libtorrent's part file — the skipped files' share of a boundary piece
# ---------------------------------------------------------------------------

PART_FILE_SUFFIX = '.parts'
# `.` + a 40-hex torrent id + `.parts`. libtorrent's storage hash is a 20-byte
# `sha1_hash` on both 1.2 and 2.0 (2.0 truncates a v2 hash to it), so 40 always.
_PART_FILE_RE = re.compile(r'^\.[0-9a-fA-F]{40}\.parts$')


def part_file_path(save_path, torrent_hash):
    """Where libtorrent keeps this torrent's part file, or '' (CLEANUP C18).

    A piece can straddle a file you download and one set to *Do not download*.
    libtorrent still writes the whole piece, so the skipped file's share goes
    into a **part file** named `.<infohash>.parts`, directly in the torrent's
    save path: beside its folder, not inside it. Read from libtorrent's own
    storage (RC_2_0: `m_part_file_name("." + to_hex(info_hash) + ".parts")`,
    opened at `combine_path(m_save_path, m_part_file_name)`), where the hash is
    `info_hashes().get_best()`. That is exactly what qBittorrent reports as a
    torrent's `hash` (`InfoHash::toTorrentID` returns `get_best()`), so the name
    follows from the listing alone.

    No torrent's file listing names it, so it read as an orphan and Cleanup
    offered it for `rm` with "the only copy" beside it. Deleting it loses those
    boundary pieces, and the torrent cannot serve them until a recheck fetches
    them again.

    Joined with `os.path.join`, as the listing's own claims are, so it equals the
    key the walk builds for the same file.
    """
    h = str(torrent_hash or '').strip().lower()
    if not save_path or not h:
        return ''
    return os.path.join(save_path, f'.{h}{PART_FILE_SUFFIX}')


def is_part_file_name(name):
    """True for a file name spelled like a libtorrent part file."""
    return bool(_PART_FILE_RE.match(str(name or '')))


def _skips_files(priorities):
    """True / False / None — does this torrent set any file to *Do not download*?

    Priority 0 is qBittorrent's *Do not download*. `None` is "could not
    determine" (no listing, or a listing whose entries carry no priority), which
    `part_file_claims` answers by looking on disk.
    """
    if priorities is None:
        return None
    unknown = False
    for p in priorities:
        try:
            if int(p) == 0:
                return True
        except (TypeError, ValueError):
            unknown = True
    return None if unknown else False


def part_file_claims(save_path, torrent_hash, priorities=None):
    """`[part file path]` when this torrent has one on disk, else `[]`.

    Stat'ed only where one can exist: a torrent that skips a file, or one whose
    priorities could not be read. A library that skips nothing pays no stat and
    its `file_map` is byte-identical to before, which keeps `file_map_size`, the
    plausibility guard's baseline, unmoved. Claimed only when the file is there,
    so the map never counts a path that does not exist.
    """
    path = part_file_path(save_path, torrent_hash)
    if not path or _skips_files(priorities) is False:
        return []
    return [path] if os.path.isfile(path) else []


def _posix(path):
    return (path or '').replace('\\', '/')


def norm_abs(path):
    """A path spelled for comparison: `/` separators, no `//`, `.` or `..`.

    The one spelling every path comparison in the app shares. It was three
    copies, `app._norm_abs`, `audit._norm_abs` and `scripts._abs`, each
    documented as the one (CODE_REVIEW_2026-09-27 CR14); those names are now
    this. Unconditional, so the checked-in tests take the branch the container
    takes: the audit joins with `os.path.join`, which is `\\` on a Windows dev
    machine. Normalising can only make more paths compare equal. In Cleanup's
    re-verify a match drops a file from the script, and in Dedupe a Linux name
    holding a real backslash reads as missing, `stale`, which cannot be
    selected: the fail-safe direction in both.
    """
    p = str(path or '').replace('\\', '/')
    return posixpath.normpath(p) if p else ''


def nfc(path):
    """`path` in Unicode NFC, for matching a name on disk against a client's (CLEANUP C25).

    One name can be stored in two Unicode forms: `é` as one code point (NFC) or
    as `e` plus a combining accent (NFD). A Mac writes NFD over SMB, and some
    filesystems normalise names on the way in, so the disk and the client can
    spell the same file two ways. Compared as raw strings, the file read as an
    orphan and the torrent as missing it. qui's Orphan Scan matches in NFC for
    the same reason.

    **A key for comparing, never a path to act on**: on a filesystem that keeps
    names byte for byte, the NFC spelling of an NFD file doesn't exist, so
    nothing that opens, stats or writes a script line may use it. ASCII, which
    is nearly every path, comes back unchanged after `str.isascii()`, which is
    constant time.
    """
    return path if path.isascii() else unicodedata.normalize('NFC', path)


def torrent_complete(progress, completion_on):
    """True | False | None — is this torrent's payload whole?

    A **fallback chain, deliberately not a union.** Measured 2026-09-11 against
    a live client (ROADMAP §0.4):

    * `progress` is already computed over the **wanted** files. A season pack
      with five files set to *Do not download* — 32% of its payload wanted —
      reports `progress == 1.0` and `amount_left == 0`, because libtorrent
      computes `total_wanted_done / total_wanted` while the UI's 42.5% is
      `completed / total_size`. So `progress` alone is correct for the
      deprioritized case, and the per-file fan-out once held in reserve as "the
      fully correct rule" is exactly what `progress` already does.
    * `completion_on` is therefore the answer only when `progress` is missing,
      and **must not be OR'd with it**. A torrent that completed and was later
      rechecked (files deleted, a partial re-download) has `progress < 1.0`
      while `completion_on` retains its original timestamp; the union reads that
      as complete, which fails in the one direction DEDUPE F6 says must not —
      including an unfinished file in a duplicate group is how two torrents get
      hardlinked onto one inode and both end up corrupt. An `or` over a reliable
      signal can only ever add false completes.
    * `None` means the client exposed neither field. It is the same "could not
      ask" this module's other primitives carry, and each consumer resolves it
      in its own fail-safe direction: dedupe excludes the file, Triage shows the
      row with its status, orphan classification claims the payload either way.
    """
    if progress is not None:
        try:
            p = float(progress)
        except (TypeError, ValueError):
            p = None
        if p is not None:
            # Measured 0-1 on both backends. A value above 1.0 is read as a
            # 0-100 scale, because reading 42.5 as "complete" is the corrupting
            # direction. That guard is partial, not an inferred scale (CR13): on
            # a 0-100 scale exactly 1.0 means 1% and still reads complete, which
            # no single value can tell apart. A backend that ever answers 0-100
            # must say so where it calls this.
            return p >= 100.0 if p > 1.0 else p >= 1.0
    if completion_on is not None:
        try:
            return int(completion_on) > 0
        except (TypeError, ValueError):
            return None
    return None


# ---------------------------------------------------------------------------
# Status — what the client is doing with a torrent
# ---------------------------------------------------------------------------

# qBittorrent's state strings, which qui passes on as they are.
# `forcedUploadingUP` and `forcedDownloadingDL` are spellings qui has used.
#
# **A queued or checking seed is seeding** (2026-11-23). Only `uploading`,
# `stalledUP` and `forcedUP` used to count, so a client that queues its seeds
# read low on the Trackers page all the time, and a scan that landed while the
# client was starting up or rechecking read low until the next scan. A
# stopped, errored or missing-files torrent still isn't seeding.
SEEDING_STATES = frozenset({
    'uploading', 'stalledUP', 'forcedUP', 'forcedUploadingUP', 'queuedUP', 'checkingUP'})
DOWNLOADING_STATES = frozenset({
    'downloading', 'stalledDL', 'forcedDL', 'forcedDownloadingDL'})


def torrent_status(state, progress=None, completion_on=None):
    """'Seeding' | 'Downloading' | 'Paused': the word a file record carries.

    One rule for both backends; they had a copy each, and qbit's read a forced
    download as Paused. `status` is what the client is *doing*, and whether the
    bytes are whole is `torrent_complete`'s question (R2), which this answer
    never stands in for.

    Two states don't say which side a torrent is on: `moving` (to a new save
    path) and `checkingResumeData` (the client starting up). Either is seeding
    once it has finished downloading. For `moving` that's `torrent_complete`.
    While a torrent is being checked, qBittorrent reports the check's own
    progress (`TorrentImpl::progress` returns libtorrent's figure while
    `isChecking()`), so for `checkingResumeData` only `completion_on` says it
    finished. A torrent that finished once and was rechecked to partial reads
    Seeding until its startup check ends, which costs one scan's figure on the
    Trackers page and nothing else: its `incomplete` flag is unaffected.
    """
    if state in SEEDING_STATES:
        return 'Seeding'
    if state in DOWNLOADING_STATES:
        return 'Downloading'
    if state == 'moving':
        finished = torrent_complete(progress, completion_on)
    elif state == 'checkingResumeData':
        finished = torrent_complete(None, completion_on)
    else:
        return 'Paused'
    return 'Seeding' if finished else 'Paused'


def content_rooted_paths(content_path, torrent_name, file_names):
    """Where a torrent's files sit right now, rooted at the client's `content_path`.

    `save_path` is the payload's *final* location. `content_path` is where the
    client says it is at this moment, which is the one that survives an
    incomplete directory (CLEANUP C4b): with a temp path configured, an
    in-flight torrent's bytes are under it and `save_path/name` holds nothing.

    **`content_path` is sometimes a file and sometimes a directory** — qBittorrent
    defines it as the absolute file path for a single-file torrent and the root
    folder for a multi-file one. Most completed torrents have
    `content_path == save_path/name`; the ones that differ are
    single-file torrents inside a release folder, where it descends one level
    past it (ROADMAP §0.4). Treating it as a directory unconditionally returns
    nothing for every one of them.

    Joined posix-style, not with `os.path.join`. A client file name already
    contains `/` separators, so joining one onto a root with the native
    separator yields a path that mixes both on Windows and can no longer be
    compared with the path built from `save_path` — which would make the
    de-duplication in `incomplete_claims` platform-dependent and, per CLAUDE.md's
    `_local_to_abs` note, make the checked-in tests exercise a different branch
    than the container.
    """
    if not content_path:
        return []
    names = [n for n in file_names if n]
    if not names:
        return []
    root = _posix(content_path).rstrip('/')
    if len(names) == 1 and \
            root.rsplit('/', 1)[-1] == _posix(names[0]).rstrip('/').rsplit('/', 1)[-1]:
        return [root]
    prefix = (_posix(torrent_name).rstrip('/') + '/') if torrent_name else ''
    out = []
    for n in names:
        rel = _posix(n)
        rel = rel[len(prefix):] if prefix and rel.startswith(prefix) else rel
        out.append(f"{root}/{rel.lstrip('/')}")
    return out


def incomplete_claims(content_path, torrent_name, file_names, final_paths):
    """Extra on-disk paths an unfinished torrent's payload may occupy.

    Two client options move the bytes away from where the file listing says they
    will end up, and both make a live download read as an orphan: a separate
    incomplete directory (`content_path` follows it) and the `.!qB` suffix. Both
    are opt-in and neither is in TRaSH's layout, which is why CLEANUP C4 is a
    per-install question rather than a critical — but where they are on, nothing
    downstream can tell the difference between "being written right now" and
    "nothing claims this".

    Claiming the extra spellings is free where the options are off: the derived
    paths are then identical to `final_paths` and dedupe to nothing. Only
    computed for torrents that are not known-complete, so a healthy library's
    `file_map` is byte-identical to before — which also keeps the plausibility
    guard's `file_map_size` baseline unmoved.

    The `.!qB` variants keep the caller's own spelling of each final path, since
    those have to match the keys the walk builds; only the equality test is
    separator-agnostic.
    """
    claims = []
    seen   = {_posix(p) for p in final_paths}

    def _claim(p):
        key = _posix(p)
        if key not in seen:
            seen.add(key)
            claims.append(p)

    for p in content_rooted_paths(content_path, torrent_name, file_names):
        _claim(p)
    for p in list(final_paths) + list(claims):
        _claim(p + INCOMPLETE_SUFFIX)
    return claims


def remap_path(path, remote_path, local_path):
    """Translate a client-side absolute path into auditorr's view of it.

    Both backends did this inline for `save_path` only. `content_path` needs the
    identical treatment or claiming it claims a path the walk can never match.
    """
    if not (path and remote_path):
        return path
    if path.startswith(remote_path) and path[len(remote_path):][:1] in ('/', ''):
        return local_path + path[len(remote_path):]
    return path


def _walk_payload(root):
    """Every file at or under `root`; [] if it is neither a file nor a directory."""
    try:
        if os.path.isfile(root):
            return [root]
        if not os.path.isdir(root):
            return []
        found = []
        for dir_root, _, dir_files in os.walk(root):
            for fname in dir_files:
                found.append(os.path.join(dir_root, fname))
        return found
    except OSError:
        return []


def disk_fallback_paths(save_path, torrent_name, content_path=''):
    """On-disk file paths for a torrent whose client file listing failed.

    A failed listing is an *unknown*, and an unknown left alone becomes a
    positive claim of orphanhood by default — every file of that torrent turns
    up in the walk with no client entry against it. Enumerating the payload from
    disk converts the unknown into a conservative *claimed* instead, which is
    the fail-safe direction and the only thing that lets a failure be attributed
    to specific paths at all: the paths are precisely what the listing failed to
    return.

    Both `content_path` and `save_path/name` are walked and the results
    **unioned**, rather than taking whichever answers first. `content_path` is
    what this argument was added for — a torrent downloading into a temp
    directory has no bytes at `save_path/name` at all, so the fallback was
    looking in the right place only for torrents that had already finished
    (ROADMAP §0.3) — but preferring it would *narrow* the answer for the
    commonest shape it differs on: a single-file torrent inside a release
    folder, where `content_path` is the file and `save_path/name` is the folder
    holding it plus any sidecars. Over-claiming is the fail-safe direction for a
    failed listing, by this function's own argument, and the union also leaves
    completed torrents claiming exactly what they claimed before this argument
    existed. `content_path` is branched on rather than walked blindly, per
    `content_rooted_paths`.

    Returns [] when nothing is found at either — which is itself information,
    and is counted as `listing_unresolved` rather than passed off as "no files".
    """
    roots = []
    if content_path:
        roots.append(content_path)
    if save_path and torrent_name:
        roots.append(os.path.join(save_path, torrent_name))
    found, seen = [], set()
    for root in roots:
        for p in _walk_payload(root):
            key = _posix(p)
            if key not in seen:
                seen.add(key)
                found.append(p)
    return found


# Characters qBittorrent replaces with a space when it makes a folder name out
# of a category name (`Utils::Fs::toValidPath`). `/` isn't one: it separates a
# subcategory from its parent.
_QBT_INVALID_PATH_CHARS = re.compile(r'[:?"*<>|]+')


def _is_abs(path):
    return path.startswith('/') or bool(re.match(r'^[A-Za-z]:/', path))


def _category_dir(name, categories, default_save_path, use_subcategories):
    """One category's folder, the way qBittorrent's `categorySavePath` works it out.

    Its own save path if it has one (relative is under the default save path).
    With none, a subcategory nests under its parent's folder when subcategories
    are on, and anything else is the default save path plus the name. `''` when
    the answer needs a default save path the client didn't give.
    """
    opts = categories.get(name) if isinstance(categories, dict) else None
    own = (opts.get('savePath') or opts.get('save_path')) if isinstance(opts, dict) else ''
    own = _posix(str(own or ''))
    if own:
        if _is_abs(own):
            return posixpath.normpath(own)
        return posixpath.normpath(posixpath.join(default_save_path, own)) if default_save_path else ''
    if use_subcategories and '/' in name.strip('/'):
        parent, _, last = name.strip('/').rpartition('/')
        base = _category_dir(parent, categories, default_save_path, use_subcategories)
    else:
        base, last = default_save_path, name
    if not base:
        return ''
    return posixpath.normpath(posixpath.join(base, _QBT_INVALID_PATH_CHARS.sub(' ', last)))


def client_save_dirs(preferences, categories):
    """The folders qBittorrent saves into besides a torrent's own save path (CLEANUP C27).

    The default save path, every category's folder (`_category_dir`) and the
    incomplete-downloads folder when it's on: an empty one of these is about to
    be saved into again, so it's never an empty folder for Cleanup to offer.
    Client-side spelling; the caller remaps. **None when either answer isn't a
    dict**: could not ask, so the scan offers no empty folder at all (R1).
    """
    if not isinstance(preferences, dict) or not isinstance(categories, dict):
        return None
    default = _posix(str(preferences.get('save_path') or '')).rstrip('/') or ''
    nest = bool(preferences.get('use_subcategories'))
    dirs = [_category_dir(str(name), categories, default, nest) for name in categories]
    if default:
        dirs.append(default)
    if preferences.get('temp_path_enabled') and preferences.get('temp_path'):
        dirs.append(_posix(str(preferences['temp_path'])))
    return [d for d in dirs if d]


def content_root(save_path, torrent_name, content_path=''):
    """Where a torrent's payload sits, for naming it: `save_path/name`, else `content_path`.

    `save_path/name` first, because it's the folder `disk_fallback_paths` walks
    that holds the sidecars as well, so it's what a stray file sits in. Posix.
    """
    if save_path and torrent_name:
        return posixpath.join(_posix(save_path), _posix(torrent_name))
    return _posix(content_path or save_path or '')


def torrent_claimed_paths(save_path, torrent_name, content_path, file_names, complete,
                          torrent_hash='', priorities=None):
    """Every on-disk path one torrent claims — **the** claim rule, in one place.

    "Orphaned" is the absence of a claim, so what counts as a claim decides what
    Cleanup offers for `rm`. It used to be written inline in both backends'
    `fetch_file_map` loops, and CLEANUP C3's live re-verify needs to ask the
    same question of a single torrent at script generation. A second copy of
    the rule there would be a rule that disagrees with the audit, and the one
    direction it must never disagree in is claiming less. So both backends and
    `app._cleanup_live_claims` call this.

    `save_path` and `content_path` are already remapped to auditorr's view
    (`remap_path`). `file_names` is the client's per-torrent listing, relative
    to `save_path`, or **`None` when the listing is not usable** — and *which*
    listings are unusable is the caller's to decide, deliberately: the qBittorrent
    backend means "the call failed", while qui also treats an empty listing that
    way because qui may not expose per-torrent file lists at all. Keeping that
    decision at the call site is what keeps each backend's `file_map`
    byte-identical to what it built before this function existed — and
    `file_map_size` is the plausibility guard's baseline.

    A torrent claims:

    * its listing's names joined on `save_path` — with `os.path.join`, as both
      backends always did (see `content_rooted_paths` for why the *extra* claims
      are posix; changing this join would move `file_map_size`);
    * plus `incomplete_claims(...)` when it is not known to be complete (C4a/C4b);
    * or, with no usable listing, `disk_fallback_paths(save_path, name,
      content_path)` — which over-claims, the fail-safe direction, and returns
      `[]` when nothing is on disk at either root. The caller counts that as
      `listing_unresolved`; it is never "this torrent has no files";
    * and in both cases its libtorrent part file, when it has one on disk
      (`part_file_claims`, C18). `torrent_hash` names it and `priorities` (one
      per listed file, or `None`) says whether to look. The fallback adds it only
      beside a payload it found: where it found nothing, the save path is an
      unresolved root, and everything under it is already `unverified`.
    """
    if file_names is None:
        found = disk_fallback_paths(save_path, torrent_name, content_path)
        if not found:
            return found
        # The part file sits beside the payload, so the fallback's walk of
        # `save_path/name` never reaches it.
        return found + part_file_claims(save_path, torrent_hash)
    full_paths = [os.path.join(save_path, n) for n in file_names]
    if complete is not True:
        # An unfinished payload may not be where the listing says it will end
        # up. Adds nothing on a client with neither the temp directory nor the
        # `.!qB` suffix enabled.
        full_paths = full_paths + incomplete_claims(
            content_path, torrent_name, file_names, full_paths)
    return full_paths + part_file_claims(save_path, torrent_hash, priorities)


# Substrings (lowercased) of tracker status messages that mean the torrent is
# no longer registered on the tracker — trumped, deleted, or nuked. Seeding
# such a torrent earns nothing; it is the strongest "dead weight" signal the
# Triage workflow has. Kept conservative: passkey/authorization problems are
# NOT included because the torrent itself may still be alive.
UNREGISTERED_TRACKER_PATTERNS = (
    'unregistered',
    'not registered',
    'torrent not found',
    'torrent does not exist',
    'torrent not exists',
    'infohash not found',
    'torrent has been deleted',
    'torrent deleted',
    'trumped',
    'nuked',
)


# Merge priority for per-path tracker health when several torrents claim the
# same file (cross-seeds): least-dead wins — a path with any live torrent
# must never be classified as a dead seed, because deleting its files would
# break that live torrent.
HEALTH_RANK = {'unregistered': 0, 'unknown': 1, 'not_working': 2, 'working': 3}


def classify_tracker_entries(entries):
    """Classify a torrent's tracker list into a single health verdict.

    entries: [{'url': str, 'status': int|None, 'msg': str}] — qBittorrent
    tracker status codes: 0=disabled, 1=not contacted, 2=working, 3=updating,
    4=not working; qBittorrent 5.x adds 5=tracker error and 6=unreachable.

    Returns (health, msg) where health is one of
    'unregistered' | 'working' | 'not_working' | 'unknown'.
    """
    real = [e for e in entries
            if (e.get('url') or '').startswith(('http', 'udp'))]
    for e in real:
        m = (e.get('msg') or '').strip()
        if m and any(p in m.lower() for p in UNREGISTERED_TRACKER_PATTERNS):
            return 'unregistered', m
    statuses = [e.get('status') for e in real]
    if any(s in (2, 3) for s in statuses):
        return 'working', ''
    if any(s in (4, 5, 6) for s in statuses):
        first_msg = next(((e.get('msg') or '').strip() for e in real
                          if e.get('status') in (4, 5, 6) and (e.get('msg') or '').strip()), '')
        return 'not_working', first_msg
    return 'unknown', ''


# ---------------------------------------------------------------------------
# Tracker identity — a host, without its port, once per torrent
# ---------------------------------------------------------------------------

_PORT = re.compile(r':\d+$')


def strip_port(host):
    """`tracker.example:2710` → `tracker.example`. An IPv6 literal keeps its brackets.

    Also applied to the host keys of stored upload snapshots, so a tracker whose
    history was filed under `host:port` keeps that history.
    """
    if not host or ':' not in host:
        return host
    if host.startswith('['):
        end = host.find(']')
        return host[:end + 1] if end != -1 else host
    return _PORT.sub('', host)


def announce_hosts(urls):
    """The distinct tracker hosts a torrent announces to, in announce order.

    `['Unknown']` when it lists no http/udp tracker (the DHT/PeX/LSD rows are
    not URLs). **Distinct** because every per-tracker sum adds a torrent once
    for each host here: one host listed twice (an http and an https announce,
    two tiers) counted its upload twice.
    """
    hosts = []
    for url in urls:
        if not url or not url.startswith(('http', 'udp')):
            continue
        parts = url.split('/', 3)
        if len(parts) < 3:
            continue
        host = parts[2]
        if '@' in host:
            host = host.rsplit('@', 1)[-1]
        if ':' in host:
            host = strip_port(host)
        if host and host not in hosts:
            hosts.append(host)
    return hosts or ['Unknown']


_MASK64 = (1 << 64) - 1


class TrackerTally:
    """Per-tracker torrent counts and health for one scan, and the announce
    hosts that are one tracker.

    **Aliases.** Some trackers' torrents announce to two hosts (for example
    `tracker.example` and `tracker-mirror.example`), and every
    per-tracker number counted it as two trackers: two rows, its upload twice in
    the library total, and each of its files "cross-seeded" on itself. Hosts
    that are on exactly the same torrents, two or more of them, are one tracker.
    Different trackers can't pass that test: a cross-seed is a second torrent,
    so two trackers seeding the same files still have different torrent sets.
    The name kept is the host the torrents list first most often (the tracker's
    primary announce), then the shorter, then the alphabetical first.

    The aliases fold **statistics only**. A file record's `trackers` keeps every
    host, because the workflows match a host to an *arr indexer by name
    (`arr.tracker_matches_indexer`) and either host may be the one that matches.

    The set test is a signature (count, and the xor and the sum of each hash's
    64-bit `hash()`), not a set of hashes per host, so the tally is a few
    scalars per tracker whatever the library's size. `hash()` of a str differs
    between processes and is only ever compared within one scan.
    """

    def __init__(self):
        self._sig   = {}
        self._first = {}
        self.stats  = {}

    def add(self, torrent_hash, hosts, health):
        """One registration: its hosts (from `announce_hosts`) and its
        `classify_tracker_entries` verdict, `(health, msg)`."""
        k = hash(torrent_hash) & _MASK64
        verdict, msg = health or ('unknown', '')
        for i, h in enumerate(hosts):
            if h == 'Unknown':
                continue
            s = self._sig.get(h)
            if s is None:
                s = self._sig[h] = [0, 0, 0]
            s[0] += 1
            s[1] ^= k
            s[2] = (s[2] + k) & _MASK64
            if i == 0:
                self._first[h] = self._first.get(h, 0) + 1
            st = self.stats.get(h)
            if st is None:
                st = self.stats[h] = {'torrents': 0, 'not_working': 0, 'unregistered': 0}
            st['torrents'] += 1
            if verdict in ('not_working', 'unregistered'):
                st[verdict] += 1
                # The first message the client gave, for the Trackers page. Off
                # the client, like a file record's `tracker_msg`; never reaches
                # the debug report, which counts trackers and names none.
                if verdict == 'not_working' and msg and 'msg' not in st:
                    st['msg'] = msg[:300]

    def aliases(self):
        """{host: the tracker it is} for every host folded into another."""
        groups = {}
        for h, (n, x, s) in self._sig.items():
            if n >= 2:
                groups.setdefault((n, x, s), []).append(h)
        out = {}
        for members in groups.values():
            if len(members) < 2:
                continue
            keep = min(members, key=lambda h: (-self._first.get(h, 0), len(h), h))
            for h in members:
                if h != keep:
                    out[h] = keep
        return out

    def finish(self, snapshot, trackers):
        """Write the counts into the upload snapshot, fold the aliases out of it,
        and return `(sorted tracker names, aliases)`.

        A folded host's sums are its tracker's (the same torrents, each added
        once), so it is dropped, never added. `_aliases` rides the snapshot as a
        record of what was folded; '_'-prefixed, so every per-tracker loop skips it.
        """
        aliases = self.aliases()
        for h, st in self.stats.items():
            if isinstance(snapshot.get(h), dict):
                snapshot[h].update(st)
        for h in aliases:
            snapshot.pop(h, None)
        if aliases:
            snapshot['_aliases'] = aliases
        return sorted({aliases.get(t, t) for t in trackers}), aliases


def canonical_trackers(trackers, aliases):
    """A record's trackers as statistics count them: 'None' dropped, each alias
    folded into its tracker, each tracker once."""
    if not aliases:
        return [t for t in (trackers or ()) if t != 'None']
    out = []
    for t in trackers or ():
        if t == 'None':
            continue
        t = aliases.get(t, t)
        if t not in out:
            out.append(t)
    return out


# Imports come after SourceConnectionError so backends can import it without
# triggering a circular-import error (the name is already bound by the time
# Python starts importing the sub-modules).
from sources._qbit import (  # noqa: E402
    fetch_file_map        as _qbit_fetch_file_map,
    test_connection       as _qbit_test_connection,
    connection_info       as _qbit_connection_info,
    fetch_save_path_hint  as _qbit_fetch_save_path_hint,
    fetch_torrent_details as _qbit_fetch_torrent_details,
    remove_torrents       as _qbit_remove_torrents,
    list_torrents         as _qbit_list_torrents,
    fetch_torrent_file_paths as _qbit_fetch_torrent_file_paths,
)
from sources._qui import (  # noqa: E402
    fetch_file_map        as _qui_fetch_file_map,
    test_connection       as _qui_test_connection,
    connection_info       as _qui_connection_info,
    fetch_save_path_hint  as _qui_fetch_save_path_hint,
    fetch_torrent_details as _qui_fetch_torrent_details,
    remove_torrents       as _qui_remove_torrents,
    list_torrents         as _qui_list_torrents,
    fetch_torrent_file_paths as _qui_fetch_torrent_file_paths,
)


def _source(cfg):
    return cfg.get('TORRENT_SOURCE', 'qbit')


def fetch_file_map(cfg, unresolved_roots=None, fallback_roots=None, save_scope=None,
                   claims=None):
    """(file_map, sorted_trackers, tracker_snapshot, report).

    `report` is a `new_source_report` dict describing how completely the client
    could be asked — see the module docstring. The audit reads it to decide
    whether this scan's orphan classification is trustworthy enough to persist.

    `unresolved_roots`, when a list, receives the remapped `save_path` (and
    `content_path`, if any) of every torrent whose listing failed *and* whose
    disk fallback found nothing — the torrents counted as `listing_unresolved`.
    Their files could be anywhere under those roots, so the audit marks the
    orphans there `unverified` (CLEANUP §5.3). **An out-parameter, in memory
    only, on purpose:** the report is persisted and reaches
    `/api/debug/report`, which must stay free of paths.

    `fallback_roots`, when a list, receives the remapped content root
    (`content_root`) of every torrent whose files came from the disk fallback
    and were found: a failed listing on either backend, and an empty one on
    qui. Everything under it was claimed for that torrent, so a stray file
    there can't be seen, and the Cleanup page says so (CLEANUP C26). In memory
    only, for the same reason.

    `save_scope`, when a dict, receives `dirs`, a set of the local folders the
    client saves into (every live torrent's save path, and `client_save_dirs`),
    and `unknown`, true when an instance's preferences or categories didn't
    load. Empty-folder detection (C27) never offers one of those, and offers
    nothing when it's unknown.

    `claims`, when a `prune.ClaimGroups`, gets every registration (its key,
    all-time upload and hosts) and is told each time a path is claimed by a
    second registration, so Prune knows which torrents share a file (PRUNE P4).
    Nothing is added to the file map, so a scan without it pays nothing.
    """
    if _source(cfg) == 'qui':
        return _qui_fetch_file_map(cfg, unresolved_roots=unresolved_roots,
                                   fallback_roots=fallback_roots, save_scope=save_scope,
                                   claims=claims)
    return _qbit_fetch_file_map(cfg, unresolved_roots=unresolved_roots,
                                fallback_roots=fallback_roots, save_scope=save_scope,
                                claims=claims)


def test_connection(payload):
    if payload.get('TORRENT_SOURCE', 'qbit') == 'qui':
        return _qui_test_connection(payload)
    return _qbit_test_connection(payload)


def connection_info(cfg):
    if _source(cfg) == 'qui':
        return _qui_connection_info(cfg)
    return _qbit_connection_info(cfg)


def fetch_save_path_hint(payload):
    if payload.get('TORRENT_SOURCE', 'qbit') == 'qui':
        return _qui_fetch_save_path_hint(payload)
    return _qbit_fetch_save_path_hint(payload)


def fetch_torrent_details(cfg, items):
    """Live per-torrent detail lookup for workflow pages.

    items: [{'hash': str, 'instance_id': int|None}] — instance_id is only
    meaningful for qui. Returns {hash: details} for every hash that could be
    resolved; missing hashes simply have no entry.
    """
    if _source(cfg) == 'qui':
        return _qui_fetch_torrent_details(cfg, items)
    return _qbit_fetch_torrent_details(cfg, items)


def remove_torrents(cfg, items, delete_files=True):
    """Delete torrents (and optionally their files) from the client.

    items: [{'hash': str, 'instance_id': int|None}] — instance_id is only
    meaningful for qui. Returns the number of torrents submitted for deletion.
    Destructive: callers must check the ALLOW_CLIENT_DELETE config flag first.
    """
    if _source(cfg) == 'qui':
        return _qui_remove_torrents(cfg, items, delete_files)
    return _qbit_remove_torrents(cfg, items, delete_files)


def list_torrents_detailed(cfg):
    """(rows, report) — the listing plus which instances actually answered.

    Callers that can act on a partial answer (report it, narrow a group, refuse
    a delete) use this. Everything else uses `list_torrents`, which refuses a
    partial answer outright rather than handing over a short list that looks
    complete.
    """
    if _source(cfg) == 'qui':
        return _qui_list_torrents(cfg)
    return _qbit_list_torrents(cfg)


def list_torrents(cfg):
    """Live, light listing of every torrent (Trumped workflow group resolution).

    Raises `SourceConnectionError` if any instance failed to answer. A short
    listing is not a smaller answer here, it is a wrong one: a cross-seed group
    resolved against it loses the members that lived on the instance that did
    not reply, and `execute` then deletes their payload out from under them.
    """
    rows, report = list_torrents_detailed(cfg)
    failed = report.get('instances_failed') or []
    if failed:
        names = ', '.join(f.get('name', '?') for f in failed[:3])
        raise SourceConnectionError(
            f"{len(failed)} of {report.get('instances_total', '?')} torrent-client "
            f"instance(s) could not be listed ({names}). The listing would be "
            f"incomplete, so it is not being used.")
    return rows


def fetch_torrent_file_paths(cfg, items):
    """Client-side file paths per torrent — {hash: [paths] | None}.

    **`None` means the listing could not be fetched; `[]` means the client
    answered that there are none.** Callers must not conflate them: an empty
    list tests as "shares no paths with anything", which silently shrinks every
    set membership built from it — a cross-seed group down to its seed, a
    removal partition down to "nothing else claims these files".
    """
    if _source(cfg) == 'qui':
        return _qui_fetch_torrent_file_paths(cfg, items)
    return _qbit_fetch_torrent_file_paths(cfg, items)
